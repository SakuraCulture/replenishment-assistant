"""Read-only presentation of warehouse fulfilment facts and their coverage."""
from collections import Counter
import receipt_progress as rp
import receipt_continuity as continuity
from decimal import Decimal

from analytics_stage_totals import finite_number, number
from business_flow import needs_attention
import payment_facts as paid_facts
from runtime_support import checkpoint


OWNERS = (('human','需要我处理'), ('system','系统处理中'), ('external','等待外部条件'), ('complete','已完成'))
GROUPS = {
    None: (('all', '全部订单'), *OWNERS, ('unfinished', '全部未完成'), ('today', '今日新增'),
           ('backlog', '跨日积压'), ('attention', '全流程异常'), ('recheck', '需重新核对')),
    'return': (('pending', '全部待办'), ('missing', '尚未回传'), ('recheck', '回传待核'),
               ('done', '已回传'), ('revised', '存在修订'), ('changes', '存在回传差异'), ('all', '本环节全部')),
    'operations': (('pending', '待运营签发'), ('done', '已运营签发'),
                   ('changes', '存在运营调整'), ('recheck', '资料待核'), ('all', '本环节全部')),
    'payment': (('pending', '全部待办'), *OWNERS, ('intake', '待导入财务单'), ('confirmation', '待确认付款'),
                ('payment_check', '待付款资料核对'),
                ('original_hold', '原单与付款重核'), ('purchase', '待采购生成'),
                ('purchase_review', '采购待授权或复核'), ('unbound', '平台结果待确认'),
                ('preview', '可生成采购预览'), ('generation', '待生成导入单'), ('all', '本环节全部')),
    'receipt': (('pending', '全部待办'), *rp.GROUPS, ('attention','收货环节异常'),
                *continuity.FILTERS, *OWNERS[:3],
                ('changes', '收货差异待核'), ('done', '实收已归档'), ('recheck', '待重新核对'), ('all', '本环节全部')),
    'history': (('finished', '已结束'), ('all', '全部历史订单'),
                ('revised', '存在历史修订'), ('recheck', '待重新核对')),
}
STAGE_NAMES = {
    'model': '模型建议', 'signed': '正式签发', 'return': '门店回传', 'operations': '运营签发',
    'allocation': '库存分配', 'jst_order': '实际下单', 'payment': '实际付款',
    'purchase': '翱象采购', 'receipt': '实际收货',
}


def receipt_breakdown(products, raw, cancel=None, *, details=None):
    """Compare original observed base quantities, never inferred blanks or netted SKU totals."""
    observed, unknown, names = {}, set(), {}
    for row in raw:
        checkpoint(cancel)
        sku = row.get('sku')
        if details is not None and row.get('name'):
            names[sku] = row['name']
        q = number(row.get('base_quantity'))
        if not sku or q is None or row.get('quantity_origin') in ('blank','missing'):
            unknown.add(sku)
        else:
            observed[sku] = observed.get(sku, Decimal(0)) + q
    short = extra = Decimal(0)
    short_lines = extra_lines = 0
    for sku in products.keys() | observed.keys() | unknown:
        checkpoint(cancel)
        expected = number(products[sku].get('quantity')) if sku in products else Decimal(0)
        received = observed.get(sku) if sku not in unknown else None
        if expected is None or sku not in observed:
            unknown.add(sku)
        if details is not None and (sku in unknown or expected!=received):
            product=products.get(sku) or {}
            details.append(dict(sku=sku,name=product.get('name') or names.get(sku,''),
                                outside=sku not in products,expected=expected,received=received,
                                difference=None if sku in unknown else received-expected))
        if sku in unknown:
            continue
        difference = observed[sku] - expected
        if difference < 0:
            short -= difference
            short_lines += 1
        elif difference > 0:
            extra += difference
            extra_lines += 1
    return dict(short=str(short) if short_lines or not unknown else None,
                extra=str(extra) if extra_lines or not unknown else None,
                short_lines=short_lines,extra_lines=extra_lines,pending=len(unknown))


def receipt_difference_rows(path,head,progress=lambda _:None,cancel=None):
    """Fetch detail on demand for the same effective version as the visible summary."""
    from contextlib import closing
    import order_lifecycle
    import work_repository as wr
    current=facts(head,'receipt')
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        doc=order_lifecycle.current(db,head,'receipt')
    if not doc or doc['version']!=current.get('version'):
        raise wr.Conflict('实收版本已变化，请刷新仓单后重新核对')
    rows=[]
    checked=document_facts(doc,'receipt',cancel,receipt_details=rows)
    if (not current.get('receipt_breakdown') or checked['receipt_breakdown']!=current['receipt_breakdown']
            or checked['purchase']!=current.get('purchase')):
        raise wr.Conflict('实收对照依据已变化，请刷新仓单后重新核对')
    return sorted(rows,key=lambda r:str(r['sku']))


def document_facts(document, stage, cancel, signed_products=None, *, receipt_details=None):
    """Use only explicitly saved quantities and monetary facts."""
    payload = document['payload']
    from payment_facts import effective_rows
    rows = effective_rows(document)
    basis = payload.get('basis') or {}
    if stage == 'return' and signed_products is None:
        signed_products = basis.get('products')
    quantity, missing = Decimal(0), 0
    positive = set()
    computed, priced, unpriced = Decimal(0), 0, 0
    increases = decreases = False
    for row in rows:
        checkpoint(cancel)
        value = number(row.get('base_quantity'))
        if value is None:
            missing += 1
        else:
            quantity += value
            if value > 0:
                positive.add(row['sku'])
            if signed_products is not None and value > 0:
                price = number(signed_products.get(row['sku'], {}).get('price'))
                if price is None:
                    unpriced += 1
                else:
                    priced += 1
                    computed += value * price
            if basis.get('ready') and payload.get('schema') == 2:
                before = number(row.get('upstream_quantity'))
                if before is not None or row.get('outside_basis'):
                    increases |= value > (before or 0)
                    decreases |= value < (before or 0)
    value = str(computed) if priced or signed_products is not None and not positive and not missing else None
    if stage in ('jst_order', 'payment'):
        amounts = [number(row.get('amount')) for row in payload.get('raw_rows', rows)]
        currencies = {str(row.get('currency') or '').upper() for row in payload.get('raw_rows', rows)}
        if amounts and currencies <= {'CNY', 'RMB', '人民币', '元', '¥'} and all(a is not None for a in amounts):
            value = str(sum(amounts))
        if stage=='jst_order' and payload.get('totals'):
            value = payload['totals'].get('payable')
        if stage=='payment' and payload.get('finance_document'):
            value = payload['finance_document']['goods']
    file_names = list(dict.fromkeys(f.get('name', '') for f in payload.get('files', ()) if f.get('name')))
    purchase, completed, native = None, None, {}
    raw = payload.get('raw_rows', rows)
    if stage == 'receipt' and raw and all(row.get('adapter') == 'aoxiang_actual_receipt' for row in raw):
        native = raw[0].get('aoxiang_receipt') or {}
        completed = native.get('platform_completed_at')
        observed = [number(r.get('amount')) for r in raw]
        if all(n is not None for n in observed):
            value = str(sum(observed))
        if basis.get('ready') and not payload.get('aoxiang_payment_review') and native.get('order_id'):
            ordered = [number(row.get('quantity')) for row in basis.get('products', {}).values()]
            if ordered and all(n is not None for n in ordered):
                purchase = {'quantity': str(sum(ordered)), 'skus': len(ordered)}
    differences = None
    if (stage=='receipt' and basis.get('ready') and basis.get('products')
            and not payload.get('pending') and not payload.get('aoxiang_payment_review')
            and (purchase or basis.get('stage')=='payment')):
        differences = receipt_breakdown(basis['products'],raw,cancel,details=receipt_details)
        if differences['pending']:
            quantity = None
    signed_quantity = None
    if stage == 'return' and signed_products:
        counts = [number(row.get('quantity')) for row in signed_products.values()]
        if all(n is not None for n in counts):
            signed_quantity = str(sum(counts))
    return {'version': document['version'], 'saved': document.get('saved') or document.get('at'),
            **{key: val for key,val in (payload.get('finance_document') or payload.get('totals') or {}).items()
               if key in ('payable','goods','freight')},
            'skus': len(positive), 'quantity': str(quantity) if quantity is not None and not missing else None,
            'value': value, 'unpriced': unpriced, 'source': '、'.join(file_names[:2]),
            'signed_quantity': signed_quantity,
            'increase': increases and not missing, 'decrease': decreases and not missing,
            'purchase': purchase, 'receipt_breakdown': differences,
            'purchase_diff': bool(differences['short_lines'] or differences['extra_lines'] or differences['pending']) if differences else None,
            'completed': completed,'receipt_order_id': native.get('order_id'),'receipt_observed_at':native.get('observed_at')}


def detail_facts(view, snapshot_rows, signed, cancel):
    from archive_orders import warehouse
    from result_semantics import order_amount, order_quantity
    from lifecycle_rules import basis_token

    head = view['head']
    rows = [r for r in snapshot_rows if warehouse(r) == head['warehouse']]
    model_rows = [r for r in rows if (number(r.get('AS')) or 0) > 0]
    model = {'quantity': sum((number(r['AS']) for r in model_rows), Decimal(0)),
             'skus': len({r['E'] for r in model_rows}), 'source': '原签发快照中的模型建议',
             'saved': head.get('saved')}
    values = [number(r.get('BV')) for r in model_rows]
    model.update(value=sum(v for v in values if v is not None) if any(v is not None for v in values) else None,
                 unpriced=sum(v is None for v in values))

    basis = {r['E']: {'price': r.get('V')} for r in rows if r['E'] in signed}
    signed_value, signed_quantity = Decimal(0), Decimal(0)
    priced = unpriced = 0
    signed_skus = set()
    for r in rows:
        checkpoint(cancel)
        q = number(order_quantity(r)) if r['E'] in signed else None
        if q is None or q <= 0:
            continue
        signed_quantity += q
        signed_skus.add(r['E'])
        amount = number(order_amount(r))
        if amount is not None:
            signed_value += amount
            priced += 1
        else:
            unpriced += 1
    result = {'model': model if model_rows else {},
              'signed': {'quantity': signed_quantity, 'skus': len(signed_skus),
                         'value': signed_value if priced or not signed_skus else None, 'unpriced': unpriced,
                         'version': head.get('child_revision', head['revision']), 'saved': head.get('saved'),
                         'source': head['number']}}
    returned = view['documents'].get('return')
    for stage, doc in view['documents'].items():
        if not doc or not view['health'].get(stage):
            continue
        prices = None
        if stage == 'return':
            prices = basis
        elif stage == 'operations' and returned and view['health'].get('return'):
            ops_basis = doc['payload'].get('basis') or {}
            if (ops_basis.get('dependencies') or {}).get('return') == basis_token(returned):
                prices = basis
        result[stage] = document_facts(doc, stage, cancel, signed_products=prices)
    if (result.get('receipt') or {}).get('purchase'):
        result['purchase'] = result['receipt']['purchase']
    return result


def allocation_detail(db, view, cancel, *, items=None):
    from jst_order_store import active, read_generation
    from jst_results import generation_basis, project
    from lifecycle_routes import demand_stage

    head = view['head']
    if head.get('deleted') or head['revision'] != head.get('current_revision', head['revision']):
        return {}, []
    gid = active(db, head)
    if not gid:
        if view.get('supply_end'):
            from daily_supply import saved_zero
            from lifecycle_rules import basis_token
            stages=('return','operations') if view['flow_version']==2 else ('return',)
            zero=saved_zero(db,head,{s:basis_token(view['documents'][s]) for s in stages})
            if zero and zero['shortage']:
                if items is not None:
                    items.update((r['sku'],{'name':r.get('name'),'quantity':'0'}) for r in zero['rows'])
                return dict(quantity='0',skus=0,value='0',unpriced=0,source='本轮无可供',saved=zero['at']),[r['sku'] for r in zero['rows']]
        return {}, []
    from daily_order_rounds import hold, hold_note
    if protected:=hold(db,gid):
        return {'state':'待核','source':hold_note(protected)},[]
    checkpoint(cancel)
    payload, _ = read_generation(db, gid)
    if payload['head']['revision'] != head['revision']:
        return {}, []
    projected = project(payload)
    demand = demand_stage(db, head)
    lock, _, _, valid, same_stock = generation_basis(db, head, gid, projected, view['health'].get(demand))
    label = '分配批次 ' + str(payload.get('batch_id') or '旧版单独分配')
    if not (valid and (lock or same_stock)):
        return {'state': '待核', 'source': label}, []
    if items is not None:
        items.update((str(row['sku']), {k:row.get(k) for k in ('name','quantity')}) for row in payload['rows'])
    by_sku = projected['flags']
    reduced = [sku for sku, flag in by_sku.items() if flag[1]]
    values = projected['quantities']
    return {'quantity': values[1] if values else None, 'skus': sum(flag[0] for flag in by_sku.values()),
            'value': projected['amounts']['allocated'] if projected['priced_rows'] or not by_sku else None,
            'unpriced': sum(flag[2] for flag in by_sku.values()),
            'source': label, 'saved': payload.get('saved')}, reduced


def facts(head, stage):
    return head.get('fulfilment_facts', {}).get(stage) or {}


def compare(head, earlier, later, metric):
    a = finite_number(facts(head, earlier).get(metric))
    b = finite_number(facts(head, later).get(metric))
    return (a, b) if a is not None and b is not None else None


def needs_recheck(row, stage=None):
    present, healthy = row.get('present', {}), row.get('health', {})
    documents = (stage,) if stage in ('return', 'operations', 'payment', 'receipt') else ('return', 'operations', 'payment', 'receipt')
    changed = any(present.get(k) and healthy.get(k) is False
                  and not (k=='payment' and row.get('reviewed_payment')) for k in documents)
    tracking = row.get('platform_tracking') or {}
    return bool(changed or ('return' in documents and row.get('legacy_incomplete'))
                or ('payment' in documents and (row.get('cancelled_payment_hold') or paid_facts.attention(row)))
                or ('receipt' in documents and tracking.get('receipt_needs_review')))


def display_group(row, stage, group, today=None):
    if not group or group in ('all', 'preview'):
        return True
    following = row.get('next')
    tracking = row.get('platform_tracking') or {}
    evidence = facts(row, stage)
    if group in ('human','system','external','complete'):
        # A posted shortage still needs a receiving review. It does not
        # reopen a healthy, bound payment in the payment history view.
        if (stage=='payment' and following in (None,'receipt') and tracking.get('linked_purchase')
                and ((row.get('health') or {}).get('payment') or row.get('reviewed_payment'))
                and not display_group(row,'payment','attention')):
            return group=='complete'
        return paid_facts.owner(row)==group
    if group == 'intake':
        return bool(tracking.get('jst_numbers')) and paid_facts.status(row)==paid_facts.WAIT
    if group == 'attention':
        if stage=='payment':
            return bool(needs_recheck(row,'payment') or row.get('execution_conflict') or row.get('purchase_history')
                        or row.get('status')=='原执行待核' or
                        row.get('status')=='采购待核对' and not row.get('purchase_preview_ready') and not row.get('automatic_handoff'))
        if stage=='receipt':
            p=row.get('receipt_progress') or {}
            return bool(needs_recheck(row,'receipt') or p.get('review') or p.get('extra') or p.get('short'))
        return needs_attention(row)
    if stage=='receipt' and group.startswith('po_'):
        p=row.get('receipt_progress') or {}
        if group=='po_diff':
            return bool(p.get('short') or p.get('extra') or p.get('quantity_conflict') or
                        p.get('amount_conflict') or p.get('pending') or p.get('amount_pending') or p.get('status')=='单位待核' or
                        p.get('sync_code') in ('RECEIPT_UNIT_UNKNOWN','RECEIPT_UNIT_CHANGED','RECEIPT_PURCHASE_CHANGED',
                                               'RECEIPT_TOTAL_CONFLICT','RECEIPT_NUMBER_UNKNOWN','RECEIPT_SKU_CONFLICT','RECEIPT_COVERAGE'))
        return group==p.get('sync_filter') or group==continuity.reason({'code':p.get('sync_code')})
    if group == 'recheck':
        return needs_recheck(row, stage)
    if group == 'unfinished':
        return following is not None
    if group == 'finished':
        return following is None
    if group == 'today':
        return row['day'] == today
    if group == 'backlog':
        return following is not None and bool(today and row['day'] < today)
    if group == 'revised':
        return bool(row.get('old_revision') or (evidence.get('version') or 0) > 1)
    if stage=='receipt' and group in ('done','pending') and (progress:=row.get('receipt_progress')) and progress.get('group'):
        return bool(progress.get('group_posted'))==(group=='done')
    if group == 'done':
        return (bool(row.get('health', {}).get(stage)) if stage != 'receipt'
                else row['status'] == '已结束' and bool(row.get('health', {}).get(stage)))
    if group == 'pending':
        if stage == 'payment':
            return following in ('payment', 'jst_payment') or needs_recheck(row, stage)
        if stage == 'receipt':
            return following == 'receipt' or tracking.get('receipt_partial') or needs_recheck(row, stage)
        return following == stage or needs_recheck(row, stage)
    if stage=='receipt' and group in rp.FLAGS:
        obs=rp.view(row)
        if obs:
            return bool(obs[rp.FLAGS[group]])
        if group=='receipt_review':
            return needs_recheck(row,stage) or bool(tracking.get('receipt_partial'))
        if group=='missing' and tracking.get('linked_purchase'):
            return False
    if group == 'missing':
        return following == stage and not row.get('present', {}).get(stage) and (
            stage != 'receipt' or not tracking.get('receipt_partial'))
    if group == 'partial':
        return bool(tracking.get('receipt_partial'))
    if group == 'generation':
        return following in ('payment', 'jst_generate') and not row.get('gid') and not tracking.get('jst_numbers') and not row.get('present', {}).get('payment')
    if group == 'payment_check':
        return following in ('payment', 'jst_payment') and (row.get('cancelled_payment_hold') or not (row.get('health', {}).get('payment') or row.get('reviewed_payment'))) and bool(row.get('gid') or tracking.get('jst_numbers') or row.get('present', {}).get('payment'))
    if group == 'original_hold':
        return bool(row.get('cancelled_payment_hold'))
    if group == 'confirmation':
        return paid_facts.status(row)==paid_facts.CONFIRM
    if group in ('purchase', 'purchase_review'):
        return not row.get('upload_running') and row['status'] == ('待建采购' if group == 'purchase' else '采购待核对')
    if group == 'unbound':
        return bool(tracking.get('await_binding')) and not tracking.get('linked_purchase')
    if group == 'changes':
        return bool(evidence.get('purchase_diff')) if stage == 'receipt' else bool(evidence.get('increase') or evidence.get('decrease'))
    return False


def scoped_value(records, stage, metric='value'):
    values = [finite_number(facts(row, stage).get(metric)) for row in records]
    known = [value for value in values if value is not None]
    partial = sum(bool(facts(row, stage).get('unpriced')) for row in records) if metric == 'value' else 0
    return (str(sum(known)) if known else None, len(known), len(values), partial)


def navigation_counts(scope):
    by_stage = Counter(row.get('next') for row in scope)
    return {
        'return': by_stage['return'], 'operations': by_stage['operations'],
        'payment': sum(by_stage[stage] for stage in ('payment', 'jst_payment')),
        'jst': by_stage['jst_generate'],
        'receipt': by_stage['receipt'], 'finished': by_stage[None],
    }


def fulfillment_summary(scope, stage, today=None):
    from upload_presentation import snapshot
    groups = (g for g, _ in GROUPS[stage])
    counts = {group: sum(bool(display_group(row, stage, group, today)) for row in scope) for group in groups}
    if stage == 'receipt' and not any(facts(row, 'receipt').get('purchase_diff') is not None for row in scope):
        counts['changes'] = None
    if stage is None:
        counts.update(navigation_counts(scope))
    pending = [row for row in scope if row.get('next') is not None]
    modes = ('value', 'quantity', 'skus')
    sources = {'return': ('signed', 'return'), 'operations': ('return', 'operations'),
               'receipt': ('purchase', 'receipt')}.get(stage, ())
    short = None
    if stage=='receipt' and scope:
        # Compare only verified purchases. A missing receipt is not a zero.
        parts=[facts(row,'receipt') for row in scope]
        if all(r.get('purchase') and r.get('receipt_breakdown') and not r['receipt_breakdown']['pending']
               and number(r['receipt_breakdown']['short']) is not None for r in parts):
            short=str(sum(number(r['receipt_breakdown']['short']) for r in parts))
    return {'counts': counts, 'orders': len(scope), 'stores': len({row['store'] for row in scope}),
            'pending_uploads':[s for r in scope if (s:=snapshot(r))] if stage in (None,'payment') else [],
            'pipeline':paid_facts.overview(scope,human_count=counts['human']) if stage in (None,'payment') else '',
            'receipt_short':short,'receiving':rp.summary(scope) if stage=='receipt' else None,
            'unfinished': len(pending), 'queue_value': scoped_value(pending, 'signed'),
            'attention': sum(bool(display_group(row, stage, 'attention')) for row in scope),
            'values': {s: {metric: scoped_value(scope, s, metric) for metric in modes} for s in sources}}


SORTS = {
    'recent': '按业务日期倒序', 'oldest': '按签发时间正序',
    'store': '按门店排序', 'value': '按签发货值排序', 'attention': '异常待核优先',
}


def sort_orders(rows, order):
    if order == 'oldest':
        return sorted(rows, key=lambda row: (row.get('saved') or row['day'], row['list_position']))
    if order == 'store':
        return sorted(rows, key=lambda row: (row['name'], row['warehouse'], row['list_position']))
    if order == 'value':
        return sorted(rows, key=lambda row: (-(number(facts(row, 'signed').get('value')) or 0), row['list_position']))
    if order == 'attention':
        return sorted(rows, key=lambda row: (not display_group(row, None, 'attention'), row['list_position']))
    return rows
