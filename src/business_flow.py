"""Read-only business navigation projections. No quantities or persisted states."""
from runtime_support import checkpoint


def needs_attention(row):
    """One projection for overview, home count and the exception drilldown."""
    from payment_facts import attention
    task = row.get('generation_task') or {}
    tracking = row.get('platform_tracking') or {}
    progress = row.get('receipt_progress') or {}
    changed = any(row.get('present', {}).get(s) and not row.get('health', {}).get(s, True)
                  and not (s=='payment' and row.get('reviewed_payment'))
                  for s in ('return', 'operations', 'payment', 'receipt'))
    return bool(changed or attention(row) or row.get('cancelled_payment_hold') or row.get('legacy_incomplete') or row.get('old_revision')
                or row.get('warehouse') == '旧版未标仓'
                or row.get('execution_conflict') or row.get('purchase_history')
                or tracking.get('receipt_needs_review')
                or tracking.get('linked_purchase') and (progress.get('short') or progress.get('extra')
                    or progress.get('quantity_conflict') or progress.get('amount_conflict'))
                or (row.get('stock_hold') and row.get('next') == 'jst_generate')
                or row.get('status') in ('分配待核', '原执行待核', '占用待处理')
                or (row.get('status')=='采购待核对' and not row.get('purchase_preview_ready') and not row.get('automatic_handoff'))
                or task.get('status') in ('failed', 'blocked', 'needs_review'))


def home_projection(records, batches):
    groups = {s: [] for s in ('return', 'operations', 'payment', 'receipt', 'attention')}
    signed = {}
    unfinished = []
    production = {'allocation': [], 'platform': [], 'purchase': []}
    for row in records:
        if row.get('next'):
            unfinished.append(row)
        if row.get('day'):
            fields = ('oid', 'warehouse', 'revision', 'digest', 'snapshot_digest', 'store', 'saved')
            signed.setdefault(row['day'], []).append({k: row[k] for k in fields if k in row})
        stage = {'jst_payment': 'payment', 'jst_generate': 'payment'}.get(row.get('next'), row.get('next'))
        if stage in groups:
            groups[stage].append(row)
        if needs_attention(row):
            groups['attention'].append(row)
        tracking = row.get('platform_tracking') or {}
        health = row.get('health') or {}
        if row.get('status') in ('待建采购', '采购待核对'):
            production['purchase'].append(row)
        elif stage == 'payment' and not row.get('cancelled_payment_hold') and not row.get('locked') and not tracking.get('jst_numbers') and not health.get('payment'):
            demand = 'operations' if row.get('flow_version') == 2 else 'return'
            if health.get(demand):
                production['platform' if row.get('generation_current', bool(row.get('gid'))) else 'allocation'].append(row)
    active = next((b for b in batches if b['status'] in ('active', 'paused')
                   and sum(b['counts'].get(s, 0) for s in ('pending', 'failed'))), None)
    return {'groups': groups, 'latest_batch': active, 'total': len(records),
            'signed': signed, 'unfinished': unfinished, 'production': production, 'heads': records}


def read_home(path, cache, cancel=None, progress=lambda _: None):
    import daily_batch
    from jst_batch_store import listing
    data = daily_batch.read(path, cache, {'all_matched': True, 'platform_tracking': True}, cancel, progress)
    checkpoint(cancel)
    return home_projection(data['records'], listing(path, cancel=cancel))


def empty_message(stage, request, data):
    """Explain visible scope without guessing global counts or payment facts."""
    name = {'return': '回传', 'operations':'运营签发', 'payment': '付款', 'receipt': '收货'}.get(stage, '订单')
    scope = request.get('scope')
    if stage=='payment' and data.get('scope') and request.get('jst_generation'):
        return '当前筛选没有符合条件的付款仓单。可切换聚水潭生成状态或清空筛选。'
    if scope is not None:
        return f'限定所选 {len(scope)} 单，当前没有待处理的{name}记录。可查看本环节全部；进入其他环节仍保留这些订单。'
    if not data.get('scope'):
        return '当前日期和搜索范围没有签发单。请调整筛选；尚未签发的门店请先完成补货出单。'
    if request.get('lock'):
        return f'当前历史下单标记条件下没有适用{name}记录。可清空筛选查看。'
    if request.get('warehouse'):
        return f'当前仓没有适用{name}记录。可切换仓库或清空筛选查看。'
    if stage and request.get('stage_filter') == '待处理':
        upstream = {'return': '签发', 'operations':'门店回传', 'payment': '门店回传/运营签发及分配', 'receipt': '门店付款及翱象采购关联'}[stage]
        return f'当前范围没有待{name}订单。查看本环节全部可查已处理记录；尚未到本环节的订单，请先核对{upstream}。'
    return '当前条件没有适用记录。可清空筛选或返回订单跟踪，不代表订单已完成。'


def review_state(state, result):
    """Presentation-only; budget shortages are not blockers."""
    if state in ('计算失败', '待重算'):
        return 'blocking'
    if state != '已完成' or not result:
        return 'pending'
    s = result['summary']
    if s.get('issues') or s.get('unpriced') or s.get('holding_gaps'):
        return 'review'
    return 'ready'
