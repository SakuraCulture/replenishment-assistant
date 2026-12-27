"""Final issue edits after automatic allocation; never reruns the model or allocator.

Published result trees are immutable. Only edited rows are copied. Original
execution fields/order and store budget are retained, allowing exact restoration.
"""
from __future__ import annotations
from io_stages import timed
import copy
import hashlib
import math
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import result_semantics as sem
import work_repository as wr
from mandatory_holding import gap as mandatory_gap
from runtime_support import checkpoint
from export_progress import RowProgress

SCHEMA = 1
KINDS = {'manual':'人工调整', 'new':'新品补足', 'plan':'计划补足', 'promotion':'活动补足'}
EXEC_FIELDS = ('_candidate_qty','_candidate_amount','_execution_qty','_execution_amount',
               '_allocated_qty','_allocated_amount','_allocated_amount_exact',
               '_budget_gap','_budget_reason','_holding_gap','_budget_overrun','_quantity_normalization')


def digest(value):
    return hashlib.sha256(wr.dumps(value).encode('utf-8')).hexdigest()


def decimal(value, name='数量'):
    if isinstance(value, bool) or value is None or str(value).strip() == '':
        raise ValueError(name+'须为有效数字，空白不等于0')
    try:d = Decimal(str(value).strip())
    except InvalidOperation:raise ValueError(name+'须为有效数字') from None
    if not d.is_finite():raise ValueError(name+'不能为非有限数')
    return d


def scalar(value):
    """Use existing JSON numeric types without silent precision loss."""
    try:n = float(value)
    except (OverflowError, ValueError):raise ValueError('数量超过安全表示范围') from None
    if Decimal(str(n)) != value:raise ValueError('数量超过安全表示精度，请核对')
    return int(value) if value == value.to_integral_value() else n


def quantity(value, step):
    q, p = decimal(value), decimal(step, '箱规')
    if p <= 0:raise ValueError('箱规必须大于0')
    try:
        if q/p > Decimal(2**53-1):raise ValueError('出库单位个数超过安全表示范围')
        valid = q >= 0 and q % p == 0
    except DecimalException:raise ValueError('数量超过安全表示范围') from None
    if not valid:
        raise ValueError(f'只能填写{p:g}的非负整数倍：0、{p:g}、{2*p:g}……')
    return scalar(q)


def money_value(value):
    """Existing result money uses floats; budget proofs retain Decimal separately."""
    n=float(value)
    if not math.isfinite(n):raise ValueError('金额超过安全表示范围')
    return n


def exact_amount(d):
    if d.get('_preissue'):return decimal(d['_preissue']['amount_exact'])
    if d.get('_budget_active') and d.get('_allocated_amount_exact') is not None:return decimal(d['_allocated_amount_exact'])
    return decimal(sem.order_amount(d))


def _without_order_scope(result):
    # The ordinary-order projection is not part of the original calculation/edit evidence.
    if not any('_normal_zero_consumable' in row or '_normal_previous' in row for row in result['rows']):
        return result
    return {**result, 'rows': [
        {k:v for k,v in row.items() if k not in ('_normal_zero_consumable','_normal_previous')}
        if '_normal_zero_consumable' in row or '_normal_previous' in row else row for row in result['rows']]}


def original(result):
    result = _without_order_scope(result)
    state = result.get('preissue')
    if not state:return result
    if state.get('schema') != SCHEMA:raise ValueError('不支持的签发调整格式')
    product_blocks = state.get('product_blocks', {})
    rows = []
    for d in result['rows']:
        if d['E'] in product_blocks:
            d = {k:v for k,v in d.items() if k != '_signing_block'}
        a = d.get('_preissue')
        if not a:rows.append(d);continue
        x = {k:v for k,v in d.items() if k != '_preissue'}
        for k, saved in a['original_fields'].items():
            if saved['present']:x[k] = copy.deepcopy(saved['value'])
            else:x.pop(k, None)
        if set(x) != set(a['original_order']):raise ValueError('原自动字段与调整快照不一致')
        rows.append({k:x[k] for k in a['original_order']})
    out = {k:v for k,v in result.items() if k != 'preissue'}
    out.update(rows=rows, budget=copy.deepcopy(state['original_budget']), summary=copy.deepcopy(state['original_summary']))
    return out


def identity(result):
    rows = result['rows']; store = result['store']; by_code = {}
    for d in rows:
        code = d.get('E')
        if not isinstance(code, str) or not code or code in by_code or d.get('B') != store:
            raise ValueError('门店商品身份不唯一或混入其他门店')
        by_code[code] = d
    return by_code


def blocked(row):
    from store_consumables import REASON, is_row
    if is_row(row):return REASON
    if sem.exclusion_reason(row):return sem.exclusion_reason(row)
    if row.get('_signing_block'):return row['_signing_block']
    if row.get('_source') != '资料匹配':return '地采或商品资料未匹配，不能安排中心仓出货'
    if row.get('_preview'):return '尚未完成计算'
    if sem.issue_text(row):return sem.issue_text(row)
    for key, title in [('V','基本售价'), ('BD','箱规')]:
        try:v = decimal(row.get(key), title)
        except ValueError as exc:return str(exc)
        if v <= 0:return title+'须为有效正数'
    for key, title in [('K','可用库存'),('L','在途库存')]:
        try:decimal(row.get(key), title)
        except ValueError as exc:return str(exc)
    from app_defaults import WAREHOUSES
    if row.get('AU') not in WAREHOUSES:return '需求归属仓待核'
    if not sem.numeric(sem.order_quantity(row)):return '原执行数量待核，请先解决计算或输入问题'
    return ''


def product_block(row, reason=None):
    """Only a matched product with an execution issue is set to zero at signing."""
    from store_consumables import is_row
    if (row.get('_source') != '资料匹配' or row.get('_preview') or '_special' in row or '_material' in row
            or sem.exclusion_reason(row) or is_row(row)):
        return ''
    return row.get('_signing_block') or (blocked(row) if reason is None else reason)


def draft_needs_review(result, draft):
    """A saved draft matters only when it changes an actionable adjustment."""
    if draft is None:
        return False
    edits = draft.get('edits')
    if not isinstance(edits, dict) or result is None or 'rows' not in result:
        return True
    applied = result.get('preissue', {}).get('edits', {})
    changed = {sku for sku in edits.keys() | applied.keys() if edits.get(sku) != applied.get(sku)}
    if not changed:
        return False
    from store_consumables import is_row
    for row in result['rows']:
        sku = row['E']
        if sku not in changed:
            continue
        if not (is_row(row) or product_block(row)):
            return True
        changed.remove(sku)
        if not changed:
            return False
    return bool(changed)


def holding(row):
    return max(decimal(row['K']), Decimal(0))+max(decimal(row['L']), Decimal(0))


def target_quantity(row, strategy, target=None):
    reason = blocked(row)
    if reason:raise ValueError(reason)
    p = decimal(row['BD']); h = holding(row)
    if strategy == 'minimum':return scalar(p if h == 0 else Decimal(0))
    if strategy != 'target':raise ValueError('未知清单补足策略')
    t = decimal(target, '目标持有量')
    if t <= 0:raise ValueError('目标持有量必须大于0；不参与请取消勾选')
    return scalar((max(Decimal(0),t-h)/p).to_integral_value(rounding=ROUND_CEILING)*p)


def current_month(row):
    from warehouse_newness import for_row,row_screening_reason
    if not all(sem.numeric(row.get(k)) and not isinstance(row.get(k), bool) and row[k] == 0 for k in ('J','K')):
        return False
    if row_screening_reason(row):return False
    selected=row.get('_meta',{}).get('new_product_source')
    if selected:return selected['state']=='入选'
    basis=for_row(row)
    return basis is None or basis['new']


def stock_scope(row):
    if blocked(row):return 'unknown'
    if decimal(row['K']) > 0:return 'available'
    return 'inbound' if decimal(row['L']) > 0 else 'zero'


def _risk(kind, result, row, q, source, text):
    evidence = {'kind':kind, 'store':result['store'], 'sku':row['E'], 'warehouse':row['AU'], 'quantity':q, 'source':source}
    return {**evidence, 'id':digest(evidence), 'text':text}


def row_risks(base, row, q, source):
    risks = []; before = decimal(sem.order_quantity(row)); amount = decimal(q)
    if row.get('_product_limit'):
        from product_stock_limits import exception_text, manual_excess
        if (proof := manual_excess(row,q)) and not proof['problem']:
            risks.append(_risk('product_upper',base,row,q,source,'人工突破库存上限 · '+exception_text(proof)))
    if mandatory_gap(row,q):
        risks.append(_risk('mandatory_holding',base,row,q,source,'低于必采最低持有基数；即使零月销仍有缺货风险，请核对本次人工例外'))
    elif amount == 0 and holding(row) == 0 and any(sem.numeric(row.get(k)) and row[k]>0 for k in ('H','I','J')):
        risks.append(_risk('zero', base, row, q, source, '取消最低持有：有销量且可用/在途双零，存在缺货风险'))
    if row.get('_product_holding') and amount < before:
        from product_holding import gap_info
        gap, _ = gap_info(row, q)
        if gap:
            floor = row['_product_holding']
            text = (f"本次调整后，指定商品最低持有量目标未满足。"
                    f"目标 {floor['minimum']:g}{floor['unit']}，预计库存位置 {floor['position']+q:g}{floor['unit']}，尚差 {gap:g}{floor['unit']}。")
            risks.append(_risk('product_holding',base,row,q,source,text))
    if amount > before:
        params = base.get('effective_settings',{}).get('parameter_config',{}).get('parameters') or base.get('config',{}).get('parameters',{})
        days = params.get('cap_days',21)
        known = all(sem.numeric(row.get(k)) and not isinstance(row.get(k), bool) for k in ('BH','BN'))
        if days != 0 and known:
            h = decimal(row['K'])+decimal(row['L']); p=decimal(row['BD']); days=decimal(days)
            limit=max(days*decimal(row['BH']),min(days*decimal(row['BN']),h+amount))
            allowed=max(Decimal(0),((limit-h)/p).to_integral_value(rounding=ROUND_FLOOR))*p
            if amount > allowed:
                risks.append(_risk('cap',base,row,q,source,f'超出当时普通库存额度（{days:g}天口径）；仅本商品本次数量豁免'))
        if not known or not all(sem.numeric(row.get(k)) and row[k]>0 for k in ('AN','AM')):
            risks.append(_risk('unknown',base,row,q,source,'销量参考不足，预测持有天数或库存额度无法评估；请确认经营需求'))
    return risks


def requests(result):
    return copy.deepcopy(result.get('preissue',{}).get('edits',{}))


def preview(result, edits, day, *, lists=None, expected=None, cancel=None, progress=lambda _:None, zero_blocked=True):
    """edits is the complete desired overlay, not incremental quantity deltas."""
    checkpoint(cancel)
    if expected is not None and digest(result) != expected:raise ValueError('结果已变化，请重新核对')
    base = original(result); source = digest(base); by_code = identity(base)
    from product_stock_limits import manual_excess, validate as verify_limits
    verify_limits(base,cancel=cancel,skip_unexecutable=zero_blocked)
    if result.get('preissue') and source != result['preissue']['source']:
        raise ValueError('原自动结果已变化，不能沿用旧调整')
    unknown = set(edits)-set(by_code)
    if unknown:raise ValueError('清单商品不在本店输入中：'+'、'.join(sorted(unknown)))
    lists=copy.deepcopy(lists if lists is not None else result.get('preissue',{}).get('lists',{}))
    if lists:
        from stocking_lists import validate
        for key, listing in lists.items():
            validate(listing)
            if key!=listing['revision']:raise ValueError('清单快照标识不一致')
    members={k:{item['sku'] for item in v['items']} for k,v in lists.items()}
    out = {**base,'rows':list(base['rows'])}; normalized={}; risks=[]; changed=[]; product_blocks={}
    for i,d in enumerate(base['rows']):
        if i % 200 == 0:checkpoint(cancel);progress(RowProgress(f'校验最终清单 {i} / {len(base["rows"])}',i,len(base['rows'])))
        if zero_blocked and (block := product_block(d)):
            if d['E'] in edits and decimal(edits[d['E']].get('quantity')) != 0:
                raise ValueError(d['E']+'：'+block)
            product_blocks[d['E']] = block
            out['rows'][i] = {**d, '_signing_block': block}
            continue
        if d['E'] not in edits:continue
        if edits[d['E']].get('batch_skip'):
            if edits[d['E']].get('quantity') != 0 or edits[d['E']].get('kind') != 'manual':
                raise ValueError(d['E']+'：本批不补商品不得安排数量')
        error=blocked(d)
        if error:raise ValueError(d['E']+'：'+error)
        e = copy.deepcopy(edits[d['E']]); q = quantity(e.get('quantity'),d.get('BD'))
        kind=e.get('kind','manual')
        if kind not in KINDS:raise ValueError('未知调整类型')
        from restock_policy import guard_new
        from business_pool import guard
        guard(d,q,mode=(e.get('batch_adjustment') or {}).get('mode') or (kind if e.get('list_revision') else None))
        guard_new(base,d,kind,q)
        ref=e.get('list_revision')
        if kind!='manual' or ref:
            if ref not in members or d['E'] not in members[ref]:
                raise ValueError(d['E']+'：缺少该商品的铺货清单快照依据')
            if lists[ref]['kind']=='new':guard_new(base,d,'new',q)
        reason=str(e.get('reason','')).strip()
        if not reason or len(reason)>200:raise ValueError(d['E']+'：请填写1～200字调整原因')
        proof = manual_excess(d,q)
        if proof and (proof['problem'] or kind!='manual' or ref or e.get('batch_adjustment')
                      or e.get('stock_limit_override') is not True):
            reason_text = proof['problem'] or '请在单商品行录入数量和经营原因，并核对库存上限例外'
            raise ValueError(d['E']+'：'+reason_text)
        if not proof:
            e.pop('stock_limit_override',None)
        before=sem.order_quantity(d); changed_qty=decimal(q)!=decimal(before)
        # List membership is retained even when the target is already satisfied.
        if not changed_qty and kind=='manual' and q!=0 and not ref:continue
        e.update(quantity=q,kind=kind,reason=reason)
        if e.get('batch_skip'):
            e['warehouse'] = d['AU']  # keep the store-SKU decision across warehouse changes
        if e.get('warehouse',d['AU']) != d['AU']:raise ValueError(d['E']+'：归属仓已变化，请重新核对')
        e['warehouse']=d['AU']; normalized[d['E']]=e
        money=decimal(q)*decimal(d['V']); x=copy.deepcopy(d)
        audit={'schema':SCHEMA,'quantity':q,'amount':money_value(money),'amount_exact':str(money),'automatic_quantity':before,
               'automatic_amount':sem.order_amount(d),'delta':scalar(decimal(q)-decimal(before)),
               'kind':kind,'reason':reason,'day':day,'edited_at':e.get('edited_at'),'current_month':current_month(d) and
                   (kind!='manual' or e.get('list_revision') in lists),
               'source':copy.deepcopy(e.get('source')),'target':e.get('target'),'strategy':e.get('strategy'),
               'original_fields':{k:{'present':k in d,'value':copy.deepcopy(d.get(k))} for k in EXEC_FIELDS},
               'original_order':list(d)}
        if e.get('batch_skip'):
            audit['batch_skip'] = True
        if proof:
            audit['stock_limit_exception'] = proof
        if changed_qty:
            x.update(_candidate_qty=q,_candidate_amount=money_value(money),_execution_qty=q,_execution_amount=money_value(money),
                     _budget_gap=0,_holding_gap=mandatory_gap(d,q) or bool(q==0 and holding(d)==0 and any(sem.numeric(d.get(k)) and d[k]>0 for k in ('H','I','J'))),
                     _budget_reason='签发前明确人工调整；未重新分配其他商品')
            if d.get('_budget_active'):x.update(_allocated_qty=q,_allocated_amount=money_value(money),_allocated_amount_exact=str(money))
            x.pop('_budget_overrun',None);x.pop('_quantity_normalization',None)
        x['_preissue']=audit;out['rows'][i]=x
        risks.extend(row_risks(base,d,q,source))
        changed.append({'store':base['store'],'sku':d['E'],'name':d.get('D',''),'warehouse':d['AU'],
                        'before':before,'after':q,'delta':audit['delta'],'amount':audit['amount'],'reason':reason})
    if not normalized and not product_blocks:
        return {'result':base,'source':source,'expected':digest(result),'risks':[],'errors':[],'changes':[], 'can_apply':True}
    out['summary']=sem.summarize(out['rows'])
    budget, errors, budget_risk = _budget(base,out,normalized,source,refresh=bool(product_blocks))
    if budget_risk:risks.append(budget_risk)
    out['budget']=budget
    out['preissue']={'schema':SCHEMA,'day':day,'source':source,'edits':normalized,'lists':lists,'original_budget':copy.deepcopy(base['budget']),
                     'original_summary':copy.deepcopy(base['summary']),'risks':risks,'confirmed':[],'errors':errors}
    if product_blocks:
        out['preissue']['product_blocks'] = product_blocks
    checkpoint(cancel)
    return {'result':out,'source':source,'expected':digest(result),'risks':risks,'errors':errors,'changes':changed,'can_apply':not errors}


def _budget(base,out,edits,source,*,refresh=False):
    b=copy.deepcopy(base['budget']);errors=[];risk=None
    if not b.get('enabled'):return b,errors,risk
    manual_change = any(d.get('_preissue',{}).get('delta') for d in out['rows'])
    if not refresh and not manual_change:return b,errors,risk
    limit=decimal(b['limit']);total=sum((exact_amount(d) for d in out['rows'] if sem.orderable(d)),Decimal(0))
    if limit==0 and any(sem.numeric(sem.order_quantity(d)) and sem.order_quantity(d)>0 for d in out['rows']):errors.append('预算为0，不能签发正数量；请改量或明确修改预算')
    extra=None;rows={d['E']:d for d in out['rows']};old={d['E']:d for d in base['rows']}
    if total>limit:
        if limit<=0 or total>limit*Decimal('1.05'):errors.append('整店最终金额超过允许预算上限')
        candidates=[]
        prior=base.get('budget',{}).get('overrun',{}).get('sku')
        if prior in rows and sem.orderable(rows[prior]) and decimal(sem.order_quantity(rows[prior]))>=decimal(sem.order_quantity(old[prior])):candidates.append(prior)
        # Ordered edit sequence is recorded explicitly, independent of JSON key order.
        positions={s:i for i,s in enumerate(rows)}
        changed=sorted((s for s in edits if decimal(sem.order_quantity(rows[s]))>decimal(sem.order_quantity(old[s]))),key=lambda s:(edits[s].get('sequence',0),positions[s]))
        if changed:candidates.append(changed[-1])
        for sku in dict.fromkeys(candidates):
            d=rows[sku];cost=decimal(d['BD'])*decimal(d['V'])
            if decimal(sem.order_quantity(d))>=decimal(d['BD']) and total-cost<=limit:
                extra={'sku':sku,'warehouse':d['AU'],'quantity':d['BD'],'unit_cost':money_value(cost),'unit_cost_exact':str(cost)};break
        if not extra:errors.append('超预算不符合唯一末尾出库单位条件，不能按每次编辑或每仓重复追加')
        if not errors and manual_change:
            evidence={'source':source,'store':out['store'],'total':str(total),'limit':str(limit),'extra':extra}
            risk={'id':digest(evidence),'kind':'budget','store':out['store'],'sku':extra['sku'],'warehouse':extra['warehouse'],
                  'quantity':sem.order_quantity(rows[extra['sku']]),'text':f'整店有限超支{total-limit:g}元；仅一个末尾出库单位','evidence':evidence}
    must=sum((exact_amount(d) for d in out['rows'] if d.get('_must_sell') and sem.orderable(d)),Decimal(0))
    b.update(spent=money_value(total),spent_exact=str(total),remaining=money_value(limit-total),must_spent=money_value(must),other_spent=money_value(total-must),
             deferred=out['summary']['budget_deferred'],holding_gaps=out['summary']['holding_gaps'])
    if 'overrun' in b:
        b['overrun']={'ceiling':money_value(limit*Decimal('1.05')),'amount':money_value(max(Decimal(0),total-limit)),
                      'sku':extra['sku'] if extra else None,'quantity':extra['quantity'] if extra else 0,'max_units':1,'ratio':.05}
    return b,errors,risk


def finalize(prepared, confirmed=(), *, current=None):
    if current is not None and digest(current)!=prepared['expected']:raise ValueError('预览后结果已变化，请重新核对')
    if prepared['errors']:raise ValueError('；'.join(prepared['errors']))
    required={r['id'] for r in prepared['risks']}
    if not required<=set(confirmed):raise ValueError('请明确确认全部已列出的风险；确认只对当前数量与依据有效')
    out=prepared['result']
    if out.get('preissue'):
        out={**out,'preissue':{**out['preissue'],'confirmed':sorted(required)}}
    return out


def _verify_pool_policy(result, pending, cancel):
    """Prove an explicit policy delta on the frozen, pre-edit store snapshot.

    Replay only the policy overlay, never the sales model or new inventory.
    All store rows participate in the original choice and residual budget.
    The transaction still checks current policy versions and prior usage.
    """
    import daily_policy
    import product_holding
    def reject(row, why):
        shop = result.get('store_name') or ''
        raise ValueError(f"{shop}（{result.get('store','')}）· {row.get('AU','仓待核')} · "
                         f"{row['E']} · {row['_business_pool']['state']} · 拟签发 {sem.order_quantity(row)}："
                         f"未核实铺货依据，{why}。请在商品决策工作台按编码核对政策及拟签发量")
    base = original(result)
    first = pending[0][1]
    if not base.get('daily_policy') or not base.get('effective_settings',{}).get('daily_policies'):
        reject(first,'缺少随日常政策快照')
    # Restore pops row fields and reuses the original budget. Isolate both,
    # including stock-limit audit dictionaries changed by update_theory.
    probe = dict(base, rows=[dict(r) for r in base['rows']])
    try:
        product_holding.restore(probe)
        daily_policy.restore(probe)
        probe['budget'] = dict(probe['budget'])
        for r in probe['rows']:
            if r.get('_product_limit'):
                r['_product_limit'] = dict(r['_product_limit'])
        daily_policy.apply(probe, cancel, _trial_rows_only=True)
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        reject(first, '原政策依据不完整或无法还原')
    for index,row in pending:
        saved, expected = base['rows'][index], probe['rows'][index]
        info = expected.get('_daily_policy') or {}
        if (not info.get('leader') or not info.get('before') or info['base'] != 0 or info['daily'] != 0
                or saved.get('_daily_policy') != info or saved.get('B') != result.get('store')
                or not result.get('store') or blocked(saved)
                or bool(saved.get('_budget_active')) != bool(probe['budget'].get('enabled'))
                or any(saved.get(k) != expected.get(k) for k in daily_policy.FIELDS)
                or sem.order_quantity(saved) != info['applied'] or sem.order_quantity(row) > info['applied']):
            reject(row,'政策归属、原量、预算或金额与本批依据不符')


def validate_result(result, day, *, cancel=None):
    from restock_policy import guard_new
    pending = []
    for index,row in enumerate(result['rows']):
        if row.get('_new_requested',0)>0 and not product_block(row):guard_new(result)
        pool=row.get('_business_pool')
        if pool and sem.orderable(row):
            if (pool['state']=='仅在途' or (pool['state']=='未经营' and
                    not row.get('_new_requested') and not row.get('_must_sell') and
                    (not row.get('_preissue') or not pool.get('reintroduce')))):
                pending.append((index,row))
    if pending:
        _verify_pool_policy(result, pending, cancel)
    state=result.get('preissue')
    if not state:
        if any('_preissue' in d or '_signing_block' in d for d in result['rows']):raise ValueError('调整行缺少整店校验依据')
        from product_stock_limits import validate as verify_limits
        verify_limits(result,cancel=cancel,skip_unexecutable=True)
        return
    result = _without_order_scope(result)
    if state.get('day')!=day:raise ValueError('人工调整属于其他业务日期，请重新复核')
    prepared=preview(result,state['edits'],day,lists=state.get('lists',{}),cancel=cancel,
                     zero_blocked='product_blocks' in state)
    rebuilt=finalize(prepared,state['confirmed'])
    if digest(rebuilt)!=digest(result):raise ValueError('最终数量、金额或调整依据校验不一致，请重新核对')
    from product_stock_limits import validate as verify_limits
    verify_limits(result,confirmed=True,cancel=cancel)


@timed
def validate_payload(payload, codes, *, cancel=None):
    drafts = payload.get('preissue_drafts', {})
    for s in codes:
        checkpoint(cancel)
        result = payload['results'][s]
        if draft_needs_review(result, drafts.get(s)):raise ValueError('门店尚有待核对的签发前调整：'+s)
        validate_result(result,payload['day'],cancel=cancel)


def _confirmed_zero(row):
    qty = sem.order_quantity(row)
    return sem.numeric(qty) and not isinstance(qty, bool) and qty == 0


def ordinary_scope(result, restricted):
    """Project the new workbook scope only at a new signature, never on an archived revision."""
    from new_products import long_previous
    from store_consumables import is_row
    rows = None
    for i, row in enumerate(result['rows']):
        marked = row.get('_normal_zero_consumable', False)
        omit = ((row['E'] in restricted or is_row(row)) and row.get('_source') == '资料匹配'
                and not row.get('_signing_block') and sem.work_eligible(row)
                and _confirmed_zero(row) and bool(sem.new_product_group(row)))
        pool=row.get('_business_pool') or {}
        extend=not pool.get('previous_scope') and long_previous(row)
        if omit != marked or extend != row.get('_normal_previous',False):
            if rows is None:
                rows = list(result['rows'])
            rows[i] = dict(row)
            if extend:
                rows[i]['_normal_previous']=True
            else:
                rows[i].pop('_normal_previous',None)
            if omit:
                rows[i]['_normal_zero_consumable'] = True
            else:
                rows[i].pop('_normal_zero_consumable',None)
    return result if rows is None else {**result, 'rows':rows}


@timed
def signing_result(result, day, *, signed_digest=None, new_focus=None, cancel=None, restricted=()):
    """Freeze the row-level zeros even if the user signs without opening final review."""
    state = result.get('preissue', {})
    if signed_digest:
        from normal_orders import fingerprint_owned
        if fingerprint_owned(result, new_focus) == signed_digest:
            return result
    if not state.get('product_blocks') and any(product_block(row) for row in result['rows']):
        verify_order_scope(result, restricted)
        prepared = preview(result, state.get('edits', {}), day, cancel=cancel)
        result = finalize(prepared, state.get('confirmed', ()))
    return ordinary_scope(result, restricted)


def verify_order_scope(result, restricted=()):
    from store_consumables import REASON, is_row
    blocked = [row['E'] for row in result['rows'] if (row['E'] in restricted or is_row(row)) and sem.work_eligible(row)
               and not _confirmed_zero(row)]
    if blocked:
        raise ValueError(f"{result['store']} · {REASON}，请核对仓商品资料并重新计算后签发（{'、'.join(blocked[:8])}）")


def list_edits(result, listing, strategy, target=None, scopes=('zero',), *, replace_manual=False, sequence=0, edits=None):
    """Pure list preview. Missing/blocked records are explicit, never fabricated."""
    from stocking_lists import validate
    validate(listing)
    by_code=identity(result);out=copy.deepcopy(edits if edits is not None else requests(result));pending=[];skipped=[]
    for item in listing['items']:
        sku=item['sku'];d=by_code.get(sku)
        if d is None:pending.append({'sku':sku,'reason':'缺本店销量库存记录'});continue
        if out.get(sku,{}).get('batch_skip'):
            skipped.append({'sku':sku,'reason':'本批不补，未覆盖'});continue
        reason=blocked(d)
        if reason:pending.append({'sku':sku,'reason':reason});continue
        if stock_scope(d) not in scopes:skipped.append({'sku':sku,'reason':'不在所选库存状态'});continue
        if out.get(sku,{}).get('kind')=='manual' and not replace_manual:skipped.append({'sku':sku,'reason':'保留已人工修改数量'});continue
        t=item.get('target') if item.get('target') is not None else target
        current=out[sku]['quantity'] if sku in out else sem.order_quantity(d)
        q=max(decimal(current),decimal(target_quantity(d,strategy,t)))
        if d.get('_product_limit'):
            from product_stock_limits import cap_quantity
            q=cap_quantity(d,q)
        from restock_policy import guard_new
        from business_pool import guard
        try:
            guard(d,q,mode=listing['kind'])
            guard_new(result,d,listing['kind'],q)
        except ValueError as exc:pending.append({'sku':sku,'reason':str(exc)});continue
        out[sku]={'quantity':scalar(q),'reason':KINDS[listing['kind']],'kind':listing['kind'],'target':t,'strategy':strategy,
                  'warehouse':d['AU'],'sequence':sequence,'edited_at':wr.now(),'list_revision':listing['revision'],
                  'source':{k:copy.deepcopy(listing.get(k)) for k in ('name','kind','revision','sources')}}
    lists={**result.get('preissue',{}).get('lists',{}),listing['revision']:copy.deepcopy(listing)}
    return {'edits':out,'lists':lists,'pending':pending,'skipped':skipped}
