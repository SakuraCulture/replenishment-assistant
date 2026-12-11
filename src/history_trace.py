"""Presentation facts from saved signing and fulfillment evidence."""
from collections import defaultdict
from decimal import Decimal

from analytics_stage_totals import finite_number as number
from archive_orders import warehouse
import result_semantics as sem
from runtime_support import checkpoint


GROUPS = (
    ('补货结果', (
        ('all', '全部商品'), ('signed', '已签发商品'), ('unsigned', '未签发商品'),
        ('manual', '签发前调整'), ('up', '人工增量'), ('down', '人工减量'),
    )),
    ('模型资格与经营', (
        ('passed', '资格通过'), ('qualification', '资格未通过'), ('turnover', '周转超阈值'),
        ('covered', '目标已覆盖'), ('recovery', '缺货恢复'), ('must', '必卖商品'),
        ('new', '新品商品'), ('issues', '商品资料待核'),
    )),
    ('约束影响', (
        ('carton', '箱规影响'), ('budget', '预算限制'), ('supply', '库存额度限制'),
        ('admission', '商品准入限制'),
    )),
)

LIFE_STAGES = (
    ('signed', '正式签发'), ('return', '门店回传'), ('operations', '运营签发'),
    ('allocation', '库存分配'), ('jst_order', '聚水潭原单'), ('payment', '付款确认'),
    ('purchase', '实际采购'), ('receipt', '实际收货'),
)

PAIRS = {
    'return': ('signed', 'return', '签发 → 回传'),
    'operations': ('return', 'operations', '回传 → 运营'),
    'allocation': ('operations', 'allocation', '运营 → 分配'),
    'purchase': ('allocation', 'purchase', '分配 → 采购'),
    'receipt': ('purchase', 'receipt', '采购 → 实收'),
    'total': ('signed', 'receipt', '签发 → 实收'),
    'payment': ('return', 'payment', '回传 → 付款（旧流程）'),
}


def known(d, key):
    value = d.get(key)
    return value if sem.numeric(value) else None


def product(row, focus):
    from new_products import category
    from normal_exports import decision

    manual = row.get('_preissue') or {}
    original = manual.get('original_fields', {})
    previous_gap = (original.get('_budget_gap') or {}).get('value')
    old_candidate = original.get('_candidate_qty')
    candidate = old_candidate.get('value') if old_candidate else row.get('_candidate_qty')
    signed_qty = sem.order_quantity(row)
    signed_amount = sem.order_amount(row)
    signed = sem.orderable(row)
    reason = decision(row)
    if row.get('_product_holding') or row.get('_product_limit'):
        from product_holding import explain
        primary, _, tail = reason.partition(' · ')
        ordinary = tail if primary in ('指定最低持有量','指定最高持有量') else reason
        reason = ' · '.join(filter(None, (explain(row), ordinary)))
    qualification = row.get('_qualification_reason')
    qualified = known(row, 'BI') if qualification not in ('周转待核', '计算异常待核') else None
    turnaround, threshold = known(row, 'P'), known(row, 'AI')
    net, rounded, stock_cap = (known(row, key) for key in ('AQ', 'BJ', 'BK'))
    added = manual.get('delta') if manual.get('kind') == 'manual' else None
    restricted = sem.exclusion_reason(row)
    flags = {'all': True, 'working': sem.work_eligible(row), 'signed': signed,
             'unsigned': sem.numeric(signed_qty) and signed_qty == 0,
             'manual': bool(manual), 'up': sem.numeric(added) and added > 0,
             'down': sem.numeric(added) and added < 0, 'passed': qualified == 1,
             'qualification': qualified == 0,
             'turnover': turnaround is not None and threshold is not None and turnaround >= 0 and turnaround > threshold,
             'covered': reason.split(' · ')[0] == '目标已覆盖',
             'recovery': reason.split(' · ')[0] in ('零销恢复', '断货保底', '极端缺货恢复', '一箱恢复'),
             'must': bool(row.get('_must_sell')), 'new': bool(sem.new_product_group(row, focus)),
             'carton': net is not None and rounded is not None and net != rounded,
             'budget': any(sem.numeric(gap) and gap > 0 for gap in (row.get('_budget_gap'), previous_gap)),
             'supply': rounded is not None and stock_cap is not None and stock_cap < rounded,
             'admission': bool(restricted), 'issues': bool(sem.issue_text(row))}
    before = manual.get('automatic_quantity')
    amount = manual.get('amount')
    prior_amount = manual.get('automatic_amount')
    return {
        'sku': str(row['E']), 'name': row.get('D') or '', 'warehouse': warehouse(row), 'barcode': row.get('F'),
        'category': row.get('_category') or (row.get('_meta') or {}).get('category') or row.get('U'),
        'type': category(row), 'model': known(row, '_base_qty'), 'suggestion': known(row, 'AS'),
        'candidate': candidate if sem.numeric(candidate) else None, 'signed': signed_qty if sem.numeric(signed_qty) else None,
        'price': known(row, 'V'), 'amount': signed_amount if sem.numeric(signed_amount) else None,
        'manual_before': before, 'manual_after': manual.get('quantity'), 'delta': manual.get('delta'),
        'manual_amount': amount-prior_amount if sem.numeric(amount) and sem.numeric(prior_amount) else None,
        'reason': reason, 'adjustment': manual.get('reason'), 'unit': row.get('G'),
        'month': known(row, 'J'), 'stock': known(row, 'K'), 'inbound': known(row, 'L'),
        'moq': known(row, 'BD'), 'qualified': {1:'通过', 0:'未通过'}.get(qualified),
        'turnover': turnaround, 'threshold': threshold, 'flags': [key for key, flag in flags.items() if flag],
    }


def by_group(products):
    groups = defaultdict(dict)
    for p in products:
        for flag in p['flags']:
            groups[flag].setdefault((p['warehouse'], p['sku']), p)
        if 'signed' in p['flags'] and p['type'] == '动销补货':
            groups['moving'].setdefault((p['warehouse'], p['sku']), p)
    return {key: {
        'count': len(entries),
        'value': sum(row['amount'] or 0 for row in entries.values()),
        'unpriced': any(row['amount'] is None for row in entries.values()),
    } for key, entries in groups.items()}


def stage_state(view, stage):
    fact = view.get('fulfillment_facts', {}).get(stage, {})
    if stage == 'signed':
        return '已完成'
    if view.get('retained_receipt'):
        if stage == 'purchase':
            return '原采购已留存'
        if stage == 'receipt':
            return '原实收已归档'
    if stage == 'purchase':
        if view.get('linked_purchase'):
            return '已关联原采购'
        if view.get('purchase_waiting'):
            return '受理待核'
    if stage == 'receipt' and view.get('receipt_partial'):
        return '部分完成'
    if fact.get('state') == '待核':
        return '资料待核'
    if view['health'].get(stage) or fact.get('quantity') is not None:
        return '已确认 0' if number(fact.get('quantity')) == 0 else '已完成'
    if view['present'].get(stage) or view['documents'].get(stage):
        return '需要重新核对'
    if stage == view.get('next'):
        return '待处理'
    if stage == 'operations' and view.get('flow_version') == 1:
        return '不适用'
    return '未发生'


def differences(row, key, legacy=False):
    before, after, _ = PAIRS[key]
    if key == 'allocation' and legacy:
        before = 'return'
    a, b = row.get(before), row.get(after)
    return b-a if a is not None and b is not None else None


def life_rows(view, signed):
    """Use the same reconciled documents, untouched official scope and effective allocation."""
    from order_lifecycle import flow_rows

    full = view['flow_version'] == 2
    docs = view['documents']
    original = {str(r[0]): r for r in (flow_rows(view) if full else view['rows'])}
    rows = {p['sku']: {'sku':p['sku'], 'name':p['name'], 'price':number(p['price']), 'unit':p['unit'],
                      'signed':number(p['signed']) if 'signed' in p['flags'] or 'unsigned' in p['flags'] else None}
            for p in signed}
    certified = {}
    for stage, doc in docs.items():
        if not doc or not view['health'].get(stage):
            continue
        certified[stage] = {str(r['sku']): r for r in doc['payload']['rows']}
    alloc = view.get('trace_allocation') or {}
    for sku, record in original.items():
        prices = rows.setdefault(sku, {'sku':sku, 'name':record[1], 'price':None, 'unit':None,
                                       'signed':number(record[2])})
        qtys = dict(zip(('return', 'operations', 'payment', 'receipt'), record[3:7])) if full else dict(zip(
            ('return', 'payment', 'receipt'), record[3:6]))
        for stage, qty in qtys.items():
            if view['health'].get(stage):
                prices[stage] = number(qty)
        prices['notes'] = record[-1] or ''
    for sku, stored in certified.get('jst_order', {}).items():
        row = rows.setdefault(sku, {'sku':sku, 'name':stored.get('name'), 'price':None, 'unit':None})
        row['jst_order'] = number(stored.get('base_quantity'))
    for sku, item in alloc.items():
        row = rows.setdefault(str(sku), {'sku':str(sku), 'name':item.get('name'), 'price':None, 'unit':None})
        row['allocation'] = number(item.get('quantity'))
    receipt = docs.get('receipt') or {}
    purchase_basis = (receipt.get('payload') or {}).get('basis') or {}
    if view.get('fulfillment_facts', {}).get('purchase', {}).get('quantity') is not None:
        for sku, item in (purchase_basis.get('products') or {}).items():
            row = rows.setdefault(str(sku), {'sku':str(sku), 'name':item.get('name'), 'price':None, 'unit':None})
            row['purchase'] = number(item.get('quantity'))
    for row in rows.values():
        sku = row['sku']
        row['review'] = any(not view['health'].get(stage) and sku in staged
                            for stage, staged in view['trace_document_skus'].items())
        row['confirmed_zero'] = any(row.get(s) == 0 for s in ('return','operations','allocation','payment','purchase','receipt'))
        row['unconfirmed'] = any(row.get(s) is None and stage_state(view, s) != '不适用'
                                 for s in ('return','operations','allocation','payment','purchase','receipt'))
        for key in PAIRS:
            delta = differences(row, key, not full)
            row['delta_' + key] = delta
            row['value_' + key] = delta * row['price'] if delta is not None and row['price'] is not None else None
    return list(rows.values())


def lifecycle_payload(view, signed):
    view['trace_document_skus'] = {
        key: {str(r['sku']) for r in doc['payload']['rows']} for key,doc in view['documents'].items() if doc
    }
    products = life_rows(view, signed)
    compact = {key: view[key] for key in ('head','status','next','note','health','present','flow_version',
                                         'fulfillment_facts','reduced_skus')}
    compact.update(rows=products, legacy_return=bool(view.get('legacy_return')),
                   linked_purchase=view.get('linked_purchase'), purchase_waiting=view.get('purchase_waiting'),
                   receipt_partial=view.get('receipt_partial'),
                   retained_receipt=view.get('retained_receipt'),
                   documents={s: {k:d.get(k) for k in ('version','saved','at')} | {'schema': d['payload'].get('schema')} if d else None
                              for s,d in view['documents'].items()})
    return compact


def count_money(money):
    return f'¥{money:,.2f}' if money is not None else '—'


def evidence(repo, order, scope, sku, selected, cancel):
    """One SKU is formatted per request; original exports retain their own verification."""
    from business_presenter import historical, quantity_stages, qualification_rows, demand_rows, field_row

    rows = historical(repo, order, scope, sku, cancel, selected=selected)
    result = order['payload']['result']
    output = {'rows':rows}
    if selected is None:
        return output
    if scope == '决策总览':
        from new_product_focus import members
        output['product'] = product(selected, members(order['payload'].get('new_focus')))
        output['version'] = sem.saved_model_version(result, order['payload'].get('model_version'))
        output['inputs'] = [field_row(selected, k) for k in ('J','AN','K','L','AG','AH','BD','V','AQ')]
        output['qualification'] = qualification_rows(selected)
        output['constraints'] = [field_row(selected, k) for k in ('BJ','BK','BQ','BU','_budget_gap')
                                 if known(selected,k) is not None]
        output['constraints'].extend([['商品准入',reason,'','按签发时留存']
                                      for reason in [sem.exclusion_reason(selected)] if reason])
        if selected.get('_product_holding') or selected.get('_product_limit'):
            from product_holding import evidence as strategy_evidence
            output['constraints'].extend(strategy_evidence(selected))
    if scope == '签发前调整':
        adjustment = selected.get('_preissue') or {}
        if adjustment:
            output['extra'] = [
                ['调整货值', count_money(product(selected, ())['manual_amount']), '', '签发前调整前后留存金额差额'],
                ['调整人员', adjustment.get('operator') or '未留存', '', ''],
                ['对应签发版本', f"V{order.get('child_revision',order['revision']):03d}", '', ''],
            ]
    if scope == '数量形成过程':
        version = sem.saved_model_version(result, order['payload'].get('model_version'))
        staged = quantity_stages(selected)
        output['stages'] = [(title,v) for title, v, _ in staged] if version and all(
            sem.numeric(v) and v>=0 for _,v,_ in staged) else []
        edit = selected.get('_preissue') or {}
        if output['stages'] and sem.numeric(edit.get('delta')) and edit['delta'] != 0:
            sign = output['stages'][-1][1]
            if edit.get('quantity')==sign and sign-output['stages'][-2][1]==edit['delta']:
                output['stages'].insert(-1,('签发前调整',sign))
        output['supplement'] = demand_rows(result, selected, version) + [
            field_row(selected,k) for k in ('BJ','BK','AR','BS','BR','BU')
            if k in selected] + qualification_rows(selected)
        if selected.get('_product_holding') or selected.get('_product_limit'):
            from product_holding import evidence as strategy_evidence
            output['supplement'].extend(strategy_evidence(selected))
    checkpoint(cancel)
    return output
