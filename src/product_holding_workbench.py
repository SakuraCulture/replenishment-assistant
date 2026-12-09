"""Daily batch visibility of the adopted store/SKU policies."""
from collections import Counter
from sqlite3 import Error as SqliteError
from time import monotonic

from business_ui import run
from product_holding import impact
from product_strategies import Repository, effective_rows
from product_strategy_ui import VIEW_HEADERS, VIEW_WIDTHS, effective_table, readonly_rows, set_widths
from runtime_support import Cancelled, checkpoint
from scheduled_snapshots import head_for


def synopsis(frozen):
    items = (frozen or {}).get('items', {})
    records = [p for entries in items.values() for p in entries]
    return {'stores': int(bool(records)), 'rules': len(records), 'products': len(items),
            'versions': sorted({p['revision'] for p in records})}


def scopes(host, codes):
    day = host.job_day
    key = day, tuple(codes)
    cache = getattr(host, '_product_holding_scope_cache', None)
    if cache and cache[0] == key and monotonic() - cache[1] < 5:
        return cache[2]
    forward = tuple(codes)
    active = Repository(host.work_repository.path).list(forward, day)
    entries = {code: {'items': {}} for code in forward}
    for (store, sku, _, rules) in effective_rows(active, day):
        entries[store]['items'][sku] = rules
    records = {code: synopsis(entry) for code, entry in entries.items()}
    host._product_holding_scope_cache = key, monotonic(), records
    return records


def store_status(host, code, current=None):
    """Adopted evidence has precedence for a running or finished store."""
    result = head_for(host.results, code)
    state = host.states.get(code, {}).get('state')
    if result is not None:
        return result.get('product_strategy_scope', synopsis(None)), '本批留存'
    if code in host.results:
        frozen = host.results[code].get('effective_settings', {}).get('product_holding')
        return synopsis(frozen), '本批留存'
    saved = getattr(host, '_calculation_settings', {})
    if code in saved and state in ('排队中','等待内存','计算中','计算失败','已停止'):
        return synopsis(saved[code].get('product_holding')), '本批留存'
    if host.readonly:
        return synopsis(None), '历史留存'
    return (current if current is not None else scopes(host, (code,))[code]), '准备采用'


def batch_text(host, codes):
    if not codes:
        return '待确定本批门店范围'
    try:
        live = scopes(host, codes) if not host.readonly else {}
        stats = [store_status(host, code, live.get(code)) for code in codes]
        return f"涉及 {sum(part['stores'] for part, _ in stats)} 家 · {sum(part['products'] for part, _ in stats)} 个门店商品组合"
    except (OSError, ValueError, SqliteError) as exc:
        return '商品策略读取待核 · '+str(exc)


def store_text(host, code):
    try:
        data, source = store_status(host, code)
        versions = '、'.join(f'V{v:03d}' for v in data['versions'])
        return f"{source} {data['rules']} 条 · {data['products']} 款" + (' · '+versions if versions else '')
    except (OSError, ValueError, SqliteError) as exc:
        return '商品策略读取待核 · '+str(exc)


def detail_rows(path, codes, day, results, stored, states, readonly, progress, cancel):
    live = Repository(path).list(codes, day) if not readonly else []
    chosen = {code: [] for code in codes}
    for policy in live:
        chosen[policy['store']].append(policy)
    source = dict.fromkeys(codes, '历史留存' if readonly else '准备采用')
    for code in codes:
        checkpoint(cancel)
        if code in results:
            rules = results[code].get('effective_settings', {}).get('product_holding')
        elif code in stored and states.get(code, {}).get('state') in ('排队中','等待内存','计算中','计算失败','已停止'):
            rules = stored[code].get('product_holding')
        else:
            continue
        source[code] = '本批留存'
        chosen[code] = [p for items in (rules or {}).get('items', {}).values() for p in items]
    rows = []
    for code, entries in chosen.items():
        for (store, sku, minimum, matches) in effective_rows(entries, day):
            rows.append((source[code], store, sku, minimum, matches))
    return rows


def open_batch(host, codes):
    from PySide6.QtWidgets import QMessageBox
    codes = tuple(codes)
    if not codes:
        return
    day = host.job_day
    try:
        records = run(host, detail_rows, (host.work_repository.path, codes, day, host.results,
                      getattr(host, '_calculation_settings', {}), host.states, host.readonly), '读取本批生效策略')
    except Cancelled:
        return
    except (ValueError, RuntimeError, OSError, SqliteError) as exc:
        QMessageBox.warning(host, '本批生效策略', str(exc))
        return
    facts = effective_table([(store,sku,minimum,matches) for _,store,sku,minimum,matches in records], host.states)
    rows = [(saved[0], *row) for saved, row in zip(records, facts)]
    readonly_rows(host, '本批生效商品经营策略', ('采用依据', *VIEW_HEADERS), rows,
                  f'{day} · {len(codes)} 家门店 · {len(rows)} 个门店商品组合 · 逐组合取同日有效下限的最大值',
                  (94, *VIEW_WIDTHS))


def read_impact(host, codes):
    previous = getattr(host, '_product_holding_impact_cache', {})
    values, cache = {}, {}
    for code in codes:
        head = head_for(host.results, code)
        if head is not None:
            values[code] = head.get('product_holding')
        else:
            result = host.results.get(code)
            if result and result.get('product_holding'):
                old = previous.get(code)
                summary = old[1] if old and old[0] is result else impact(result)
                cache[code] = result, summary
                values[code] = summary
    host._product_holding_impact_cache = cache
    return values


def caption(values):
    data = [x for x in values.values() if x]
    if not data:
        return '本批暂无商品经营策略结果'
    return (f"命中 {sum(x['hits'] for x in data)} 个组合 · 理论追加 ¥{sum(x['extra_value'] for x in data):,.2f}"
            f" · 自动追加 ¥{sum(x['arranged_value'] for x in data):,.2f} · 未满足／待核 {sum(x['unmet'] for x in data)} 项")


def show_impact(host, codes):
    data = read_impact(host, codes)
    overall = Counter()
    for value in data.values():
        if value:
            overall.update({k: v for k, v in value.items() if k != 'reasons'})
    def lines(value):
        return [value[k] for k in ('hits','raised','extra','extra_theory',
                                  'extra_value','arranged_extra','arranged_value','budget_limited_value','final_qty','final_value','unmet')]
    rows = [('合计', *lines(overall), '按当批计算节点和当前拟签发量统计')]
    for code, x in data.items():
        if not x:
            continue
        reasons = '；'.join(f'{reason}（{count}）' for reason,count in x['reasons'].items())
        rows.append((host.states[code]['name'], *lines(x), reasons))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QPushButton, QVBoxLayout
    from business_ui import grid
    from configuration_ui import fit_dialog
    from fulfillment_widgets import Metrics
    from ui_controls import label
    dialog = QDialog(host)
    dialog.setWindowTitle('商品经营策略影响摘要')
    dialog.setObjectName('productStrategyImpact')
    layout = QVBoxLayout(dialog)
    cards = Metrics(('命中组合','提高库存目标','理论追加货值','自动追加货值','未满足／待核'), '本次已完成门店')
    cards.set({'命中组合': overall['hits'], '提高库存目标': overall['raised'],
               '理论追加货值': f"¥{overall['extra_value']:,.2f}", '自动追加货值': f"¥{overall['arranged_value']:,.2f}",
               '未满足／待核': overall['unmet']})
    layout.addWidget(cards)
    layout.addWidget(label('自动追加取自预算安排记录。拟签发包含已应用的人工调整。跨商品数量按库存单位合计。', 'muted'))
    headers = ('门店','命中组合','提高目标','额外需求组合','额外理论量','额外理论货值','自动追加量',
               '自动追加货值','预算未满足货值','命中商品拟签发量','命中商品拟签发货值','未满足／待核','未满足原因')
    table, _ = grid(dialog, headers, rows)
    table.setObjectName('productStrategyImpactTable')
    set_widths(table, (145,72,72,98,92,105,94,104,120,120,125,103,240))
    layout.addWidget(table, 1)
    close = QPushButton('关闭')
    close.clicked.connect(dialog.reject)
    layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
    fit_dialog(dialog, 1460, 550)
    dialog.exec()
