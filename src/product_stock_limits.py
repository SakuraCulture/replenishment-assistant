"""Hard limits on a store/SKU's inventory position, using frozen strategy revisions."""
from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR

import result_semantics as sem
import pack_limits as pack
from preissue import decimal, money_value, quantity, scalar
from product_strategies import conflicted, has_bounds, range_for
from product_strategy_identity import row_units, unit_label, unit_names
from quantity_contract import packs
from runtime_support import checkpoint

ZERO = Decimal(0)
GROUPS = {
    'product_limit_reduced': '因最高持有量减量',
    'product_limit_over': '当前库存位置超上限',
    'product_limit_carton': '上限空间不足一箱',
    'product_limit_stop': '最高持有量为0',
    'product_limit_conflict': '库存上下限冲突',
    'product_limit_manual': '人工调整突破上限',
}
AUDIT_FIELDS = (
    ('specified_upper','指定最高持有量',112),
    ('lower','最终有效最低持有量',129), ('upper','最终有效最高持有量',129),
    ('position','当前库存位置',104), ('model_demand','原模型补货需求',112),
    ('limited_demand','上下限约束后需求',127), ('room','原始上限空间',127),
    ('legal','箱规允许的最大补货量',135), ('theoretical_cut','因上限减少的理论需求',140),
    ('candidate_cut','因上限减少的可安排数量',145), ('signed_position','预计补后库存位置',123),
    ('reason','上限限制原因',220),
    ('upper_mode','上限执行方式',112),('holding_base','指定保障基数',108),
    ('floor_gap','本仓剩余保障缺口',130),('guarantee','保障整箱量',108),
    ('full','空间内整箱量',108),('ordinary','普通上界',104),('used','前仓已用',104),
    ('before_over','原有超量',104),('extra_over','本次新增超量',116),
    ('execution','预算后安排',104),('signed','拟签发量',104),('pack_rule','换算规则版本',110),
)


def scoped(result, frozen=None, cancel=None):
    if frozen is None:
        frozen = result.get('effective_settings', {}).get('product_holding') or {}
    upper = {sku:rules for sku,rules in frozen.get('items', {}).items()
             if any(p.get('maximum') is not None for p in rules)}
    if not upper:
        return []
    groups = defaultdict(list)
    for i,row in enumerate(result['rows']):
        if i % 256 == 0:
            checkpoint(cancel)
        if row['E'] in upper:
            groups[row['E']].append(row)
    route = result.get('supply_route', {})
    priority = {route.get('primary'):0, route.get('secondary'):1}
    return [(sku,sorted(rows,key=lambda d:priority.get(d.get('AU'),2)),upper[sku]) for sku,rows in groups.items()]


def stock_position(row):
    # The same signed inventory position used by specified lower targets.
    return decimal(row['K'],'当前可用库存') + decimal(row['L'],'有效在途库存')


def facts(rows, rules, identity_issue=''):
    low, high = range_for(rules)
    units = unit_names(p.get('unit') for p in rules if has_bounds(p))
    for row in rows:
        units.update(row_units(row))
    from business_pool import lower_block
    effective_low=None if any(lower_block(row) for row in rows) else low
    fact = {'lower':effective_low,'upper':high,'unit':unit_label(units),'room':0,'position':None,
            'problem':'','policies':rules}
    mode, conflict = pack.source(rules)
    fact.update(upper_mode=mode, mode_conflict=conflict)
    problem = identity_issue or next((p["resolution_issue"] for p in rules if p.get("resolution_issue")), "")
    if conflicted(low,high):
        problem = '库存上下限冲突'
    elif len(units) > 1:
        problem = problem or '库存单位与策略不一致，待核'
    elif any(row.get('_source')!='资料匹配' for row in rows):
        problem = problem or '库存上限对应的仓商品身份待核'
    try:
        positions = {stock_position(row) for row in rows}
        if len(positions)!=1:
            raise ValueError('同一门店商品的分仓库存位置不一致，待核')
        position, = positions
        fact['position'] = scalar(position)
    except (ValueError, KeyError, ArithmeticError) as exc:
        problem = problem or '当前可用库存或有效在途待核 · '+str(exc)
    if not problem:
        fact['room'] = 0 if high==0 else scalar(max(ZERO,decimal(high)-position))
    fact['problem'] = problem
    return fact


def allowance(basis,row,used=ZERO):
    return pack.bounds(basis['lower'],basis['upper'],basis['position'],row.get('BD'),
                       basis['upper_mode'],used)


def step_limit(basis,row,used=ZERO):
    if basis['problem']:
        return {},basis['problem']
    try:
        data = allowance(basis,row,used)
        quantity(data['legal'], row['BD'])
        return {k:scalar(v) for k,v in data.items()},''
    except (ValueError,ArithmeticError):
        return {},'最小出库单位待核'


def packed_limit(room, row):
    try:
        step = decimal(row.get('BD'),'最小出库单位')
        if step <= 0:
            raise ValueError('最小出库单位须为正数')
        allowed = (decimal(room)/step).to_integral_value(rounding=ROUND_FLOOR)*step
        return quantity(allowed,step), ''
    except (ValueError, ArithmeticError):
        return 0, '最小出库单位待核'


def reason_for(audit):
    if audit['problem']:
        return audit['problem']
    if audit['upper']==0:
        return '最高持有量为0，停止新增补货'
    if audit['room']==0:
        return '可用库存及有效在途已达到最高持有量'
    if audit['legal']==0:
        if audit.get('reserved_for_peers') and audit['reserved_for_peers'] >= audit['room']:
            return '同一门店商品的剩余空间已由其他供货仓占用'
        return '剩余补货空间不足一个最小出库单位'
    if audit.get('legal',0)>audit.get('full',audit['legal']):
        return '按最低保障适配整箱' if audit['legal']>audit['ordinary'] else '正空间不足一箱，按一箱封顶'
    if audit.get('candidate_cut') or audit.get('theoretical_cut') or audit.get('later_cut'):
        return '指定最高持有量限制新增补货'
    return ''


def priced(row, amount):
    price = row.get('V')
    if amount == 0:
        return 0
    return money_value(decimal(amount)*decimal(price)) if sem.numeric(price) else None


def limit_candidates(result, frozen=None, identity=None, cancel=None):
    # Apply once after automatic candidate generation and before the store allocator.
    identity = identity if identity is not None else result.get('product_holding_identity', {})
    for sku,rows,rules in scoped(result,frozen,cancel):
        checkpoint(cancel)
        basis = facts(rows,rules,identity.get(sku,''))
        used = ZERO
        for row in rows:
            details, box_issue = step_limit(basis,row,used)
            legal = details.get('legal',0)
            # Reserve the extra minimum guarantee for the residual-budget stage.
            ordinary = details.get('ordinary',0)
            raw = row.get('_candidate_qty')
            previous = row.get('_product_limit',{})
            before = raw if sem.numeric(raw) else None
            if previous.get('candidate') == before and previous.get('candidate_cut'):
                before = previous.get('candidate_before',before)
            candidate = min(raw,ordinary) if sem.numeric(raw) else None
            if candidate is not None and raw>candidate:
                value = priced(row,candidate)
                row.update(_candidate_qty=candidate,_candidate_amount=value)
                if not row.get('_budget_active') or '_execution_qty' in row:
                    row.update(_execution_qty=candidate,_execution_amount=value)
            # A row with an explicit source (e.g. first fill) may keep an independent execution field.
            if sem.numeric(row.get('_execution_qty')) and row['_execution_qty']>ordinary:
                row.update(_execution_qty=ordinary,_execution_amount=priced(row,ordinary))
            used += decimal(candidate) if candidate is not None and candidate>=0 else ZERO
            target = sem.pre_round_target(row)
            effective = target
            if target is not None:
                if basis['lower'] is not None:
                    effective = max(target,basis['lower'])
                effective = min(effective,basis['upper'])
            state = {**basis,'problem':basis['problem'] or box_issue, 'model_target':target,
                     'effective_target':effective, 'candidate_before':before,'candidate':candidate,'legal':legal,
                     'candidate_cut':scalar(max(ZERO,decimal(before)-decimal(candidate))) if before is not None and candidate is not None else 0}
            state.update(details,pack_rule=pack.VERSION,
                         before_over=scalar(max(ZERO,decimal(basis['position'])-decimal(basis['upper']))) if basis['position'] is not None else None)
            row['_product_limit'] = state
            update_theory(row)
        if len(rows)>1 and not basis['problem']:
            # Reserve every peer's candidate for any later single-SKU increase.
            # This leaves allocation free to spend only up to the clipped candidates.
            for row in rows:
                state = row['_product_limit']
                own = decimal(state['candidate']) if state['candidate'] is not None else ZERO
                reserved = used-own
                # Preserve priority. A later guarantee already occupied by a peer
                # cannot reopen the one-pack allowance, including in list edits.
                if reserved:
                    peer, _ = step_limit(basis,row,reserved)
                    for key in ('legal','ordinary'):
                        state[key] = max(scalar(own), min(state.get(key,0),peer.get(key,0)))
                state['reserved_for_peers'] = scalar(reserved)
                state['reason'] = reason_for(state)
    return result


def update_theory(row, demand=None):
    cap = row.get('_product_limit')
    if cap is None:
        return
    basis_demand = demand if demand is not None else row.get('AQ')
    cap['model_demand'] = row.get('AQ') if sem.numeric(row.get('AQ')) else None
    if sem.numeric(basis_demand) and not cap['problem']:
        raw = max(ZERO,decimal(basis_demand))
        if cap['lower'] is not None and cap['position'] is not None:
            raw = max(raw,decimal(cap['lower'])-max(ZERO,decimal(cap['position'])))
        limited = min(raw,decimal(cap['room']))
        cap['limited_demand'],cap['theoretical_cut'] = scalar(limited),scalar(raw-limited)
        cap['theoretical_cut_value'] = (money_value((raw-limited)*decimal(row['V']))
                                       if sem.numeric(row.get('V')) and row['V']>0 else None)
    cap['reason'] = reason_for(cap)


def cap_quantity(row, desired):
    cap = row.get('_product_limit')
    if cap is None:
        return desired
    return min(decimal(desired),decimal(cap['legal']))


def manual_excess(row, proposed):
    cap = row.get('_product_limit')
    if not cap or not sem.numeric(proposed) or proposed<=0:
        return None
    allowed = cap['legal'] if cap.get('upper_mode')==pack.FLEX else cap['room']
    if decimal(proposed) <= decimal(allowed) and not cap['problem']:
        return None
    position, upper = cap['position'],cap['upper']
    projected = scalar(decimal(position)+decimal(proposed)) if position is not None else None
    excess = scalar(max(ZERO,decimal(projected)-decimal(upper))) if projected is not None else None
    value = money_value(decimal(excess)*decimal(row['V'])) if excess is not None and sem.numeric(row.get('V')) else None
    return {'upper':upper,'position':position,'proposed':proposed,'projected':projected,
            'excess':excess,'value':value,'policies':cap['policies'],'unit':cap['unit'],'problem':cap['problem']}


def exception_text(proof):
    names = '、'.join(f"{p['name']} V{p.get('revision',0):03d}" for p in proof['policies'] if p.get('maximum') is not None)
    parts = (f"有效上限 {sem.fmt(proof['upper'])}{proof['unit']}",
             '当前库存位置 '+sem.fmt(proof['position']), '拟签发 '+sem.fmt(proof['proposed']),
             '预计补后库存 '+sem.fmt(proof['projected']), '超出 '+sem.fmt(proof['excess']),
             '超出库存货值 ¥'+sem.fmt(proof['value']), names)
    return ' · '.join(parts)


def validate(result, *, confirmed=False, cancel=None, skip_unexecutable=False):
    """Verify actual store/SKU totals against the frozen rules before signing."""
    from preissue import product_block
    for sku,rows,rules in scoped(result,cancel=cancel):
        checkpoint(cancel)
        cap = facts(rows,rules,result.get('product_holding_identity',{}).get(sku,''))
        total = ZERO
        positives = []
        legal = not cap['problem']
        for row in rows:
            if skip_unexecutable and product_block(row):
                continue
            amount = sem.order_quantity(row)
            if not sem.numeric(amount) or amount<=0:
                continue
            try:
                proposed = packs(amount,row.get('BD'))*decimal(row['BD'])
                if legal and proposed > allowance(cap,row,total)['legal']:
                    legal = False
                total += proposed
            except (ValueError, ArithmeticError) as exc:
                raise ValueError(f'{sku}：最终签发箱规待核') from exc
            positives.append(row)
        if not positives or legal:
            continue
        if confirmed and not cap['problem'] and cap['upper']!=0 and len(rows)==1:
            row, = positives
            manual = row.get('_preissue',{})
            proof = manual.get('stock_limit_exception')
            if proof and proof == manual_excess(row,sem.order_quantity(row)):
                continue
        reason = cap['problem'] or f"门店商品合计 {total:g} 超出允许新增 {cap['room']:g}"
        raise ValueError(f'{result["store"]} / {sku}：库存上限校验未通过 · {reason}')


def value(row, key, final=None):
    audit = row.get('_product_limit')
    if audit is None:
        return None
    if key in ('signed','execution','extra_over'):
        qty = sem.order_quantity(row) if final is None else final
        if key=='execution':
            return row.get('_preissue',{}).get('automatic_quantity',sem.order_quantity(row))
        if key=='signed':
            return qty
        if audit['position'] is None or not sem.numeric(qty):return None
        return scalar(pack.excess(decimal(audit['position'])+decimal(audit.get('used',0)),audit['upper'],qty))
    if key == 'reason':
        proof = manual_excess(row, final if final is not None else sem.order_quantity(row))
        if proof and not proof['problem']:
            if row.get('_preissue', {}).get('stock_limit_exception') and (
                    final is None or final == sem.order_quantity(row)):
                return '已确认人工超上限'
            return '人工拟超上限，待确认'
    if key == 'specified_upper':
        values = sorted({p['maximum'] for p in audit['policies'] if p.get('maximum') is not None})
        return values[0] if len(values)==1 else ' / '.join(sem.fmt(v) for v in values)
    if key == 'candidate_cut':
        return audit.get(key,0)+audit.get('later_cut',0)
    if key == 'signed_position':
        planned = sem.order_quantity(row) if final is None else final
        if sem.numeric(planned) and audit['position'] is not None:
            return scalar(decimal(audit['position'])+decimal(planned))
        return None
    return audit.get(key)


def flags(row, final=None):
    cap = row.get('_product_limit')
    if not cap:
        return ()
    marked = []
    if cap.get('theoretical_cut') or cap.get('candidate_cut') or cap.get('later_cut'):
        marked.append('product_limit_reduced')
    if cap['position'] is not None and cap['position'] > cap['upper']:
        marked.append('product_limit_over')
    if not cap['problem'] and cap['room']>0 and cap['legal']==0:
        marked.append('product_limit_carton')
    if cap['upper']==0 and not cap['problem']:
        marked.append('product_limit_stop')
    if cap['problem']=='库存上下限冲突':
        marked.append('product_limit_conflict')
    if manual_excess(row,final if final is not None else sem.order_quantity(row)) and not cap['problem']:
        marked.append('product_limit_manual')
    return marked


def explain(row):
    cap = row.get('_product_limit')
    if not cap:
        return ''
    if cap.get('problem'):
        return cap['problem']+' · 暂停该商品新增补货'
    text = [f"最高持有量 {sem.fmt(cap['upper'])}{cap['unit']}", '库存及有效在途 '+sem.fmt(cap['position']),
            '原始空间 '+sem.fmt(cap['room']),cap.get('upper_mode',pack.STRICT), '按箱规最多 '+sem.fmt(cap['legal'])]
    if cap.get('model_target') is not None:
        text.insert(0, '原模型库存目标 '+sem.fmt(cap['model_target']))
    if cap.get('mode_conflict'):
        text.append('同值上限执行方式冲突，按严格上限，请核对')
    if cap.get('pack_rule'):
        text.append('保障量 '+sem.fmt(cap.get('guarantee'))+' · 普通上界 '+sem.fmt(cap.get('ordinary'))+
                    ' · 原有超量 '+sem.fmt(cap.get('before_over'))+' · 本次新增超量 '+sem.fmt(value(row,'extra_over')))
    if cap.get('reason'):
        text.append(cap['reason'])
    if exception := row.get('_preissue',{}).get('stock_limit_exception'):
        text.append('已确认人工超出 '+sem.fmt(exception['excess'])+' · '+row['_preissue']['reason'])
    return ' · '.join(text)


def evidence(row):
    cap = row.get('_product_limit')
    if not cap:
        return []
    policies = [(p['name']+f" V{p.get('revision',0):03d}", sem.fmt(p['maximum']), p.get('unit') or cap['unit'],
                 f"{p['id']} · {p['start']} 至 {p.get('end') or '长期有效'} · {p['reason']}")
                for p in cap['policies'] if p.get('maximum') is not None]
    values = [(title,sem.fmt(v),cap['unit'] if sem.numeric(v) else '', '当时留存')
              for key,title,_ in AUDIT_FIELDS if (v:=value(row,key)) is not None and v!='']
    values.extend((title,sem.fmt(cap[key]),'元' if key=='theoretical_cut_value' else cap['unit'],'当时留存')
                  for key,title in (('model_target','原模型库存目标'),('effective_target','约束后库存目标'),
                  ('candidate_before','上限处理前候选'),('theoretical_cut_value','理论减量货值'))
                  if cap.get(key) is not None)
    adjustment = row.get('_preissue',{})
    if proof := adjustment.get('stock_limit_exception'):
        values.append(('人工库存上限例外',sem.fmt(proof['excess']),cap['unit'],
                       exception_text(proof)+' · '+adjustment.get('reason','')))
    return [*policies,*values,('当时留存数量',sem.fmt(sem.order_quantity(row)),cap['unit'],explain(row))]
