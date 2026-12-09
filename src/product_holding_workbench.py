"""Daily batch visibility of the adopted store/SKU policies."""
from collections import Counter
from sqlite3 import Error as SqliteError
from time import monotonic

from business_ui import run
from product_holding import impact
from product_strategies import Repository, conflicted, effective_rows, range_for, synopsis
from product_strategy_ui import VIEW_HEADERS, VIEW_WIDTHS, effective_table, readonly_rows, set_widths
from runtime_support import Cancelled, checkpoint
from scheduled_snapshots import head_for


def scopes(host, codes):
    day = host.job_day
    catalog = getattr(getattr(host,'public_products',None),'data',None)
    key = day, tuple(codes), id(catalog)
    cache = getattr(host, '_product_holding_scope_cache', None)
    if cache and cache[0] == key and monotonic() - cache[1] < 5:
        return cache[2]
    forward = tuple(codes)
    active = Repository(host.work_repository.path).list(forward, day)
    entries = {code: {'items': {}} for code in forward}
    for (store, sku, _, rules) in effective_rows(active, day):
        entries[store]['items'][sku] = rules
    records = {code: synopsis(entry) for code, entry in entries.items()}
    if catalog:
        for code, entry in entries.items():
            waiting = 0
            for sku, rules in entry['items'].items():
                item = catalog.products.get(sku)
                units = {p['unit'] for p in rules}
                waiting += (conflicted(*range_for(rules)) or item is None or bool(item.identity_issue)
                            or not item.unit or units!={item.unit})
            records[code]['waiting'] = waiting
    host._product_holding_scope_cache = key, monotonic(), records
    return records


def store_status(host, code, current=None):
    """Adopted evidence has precedence for a running or finished store."""
    result = head_for(host.results, code)
    state = host.states.get(code, {}).get('state')
    if result is not None:
        return result.get('product_strategy_scope', synopsis(None)), '本批留存'
    if code in host.results:
        current = host.results[code]
        batch, cached = getattr(host, '_product_holding_result_scope_cache', (None, {}))
        if batch != id(host.results):
            cached = {}
            host._product_holding_result_scope_cache = (id(host.results), cached)
        frozen = current.get('effective_settings', {}).get('product_holding')
        token = id(current), id(frozen), current.get('task', {}).get('finished'), host.job_day
        cached_scope = cached.get(code, ())
        if not cached_scope or cached_scope[0] != token:
            cached_scope = cached[code] = (token, synopsis(frozen, current))
        return cached_scope[1], '本批留存'
    saved = getattr(host, '_calculation_settings', {})
    if code in saved and state in ('排队中','等待内存','计算中','计算失败','已停止'):
        return synopsis(saved[code].get('product_holding')), '本批留存'
    if host.readonly:
        return synopsis(None), '历史留存'
    return (current if current is not None else scopes(host, (code,))[code]), '准备采用'


def counts_text(stats):
    total = lambda key: sum(part.get(key,0) for part in stats)
    return (f"下限 {total('floor'):,} · 上限 {total('ceiling'):,} · 区间 {total('interval'):,}"
            f" · 停补 {total('stop'):,} · 冲突 {total('conflict'):,} · 待核 {total('waiting'):,}")


def batch_text(host, codes):
    if not codes:
        return '待确定本批门店范围'
    try:
        live = scopes(host, codes) if not host.readonly else {}
        stats = [store_status(host, code, live.get(code))[0] for code in codes]
        store_count = sum(part['stores'] for part in stats)
        total = sum(part['products'] for part in stats)
        unique = len({sku for part in stats for sku in part.get('skus', ())})
        coverage = f'{unique:,} 款 · ' if all('skus' in part for part in stats) else ''
        versions = sorted({v for part in stats for v in part['versions']})
        label = '、'.join(f'V{version:03d}' for version in versions)
        return (f'涉及 {store_count:,} 家 · {coverage}{total:,} 个门店商品组合 · '+counts_text(stats)
                + (' · ' + label if label else ''))
    except (OSError, ValueError, SqliteError) as exc:
        return '商品策略读取待核 · '+str(exc)


def store_text(host, code):
    try:
        data, source = store_status(host, code)
        versions = '、'.join(f'V{v:03d}' for v in data['versions'])
        caption = f"{source} {data['rules']} 条 · {data['products']} 款 · "+counts_text([data])
        return caption + (' · '+versions if versions else '')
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
                  f'{day} · {len(codes)} 家门店 · {len(rows)} 个门店商品组合 · 同日下限取最大值，上限取最小值',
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
    total = lambda field: sum(x.get(field,0) for x in data)
    return (f"下限 {total('hits'):,} · 上限 {total('ceilings'):,} · 自动追加 ¥{total('arranged_value'):,.2f}"
            f" · 理论限制货值 ¥{total('theoretical_cut_value'):,.2f} · 未满足／待核 {total('unmet'):,} 项")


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
    from configuration_ui import Tabs, fit_dialog
    from daily_desk import Brief
    from fulfillment_widgets import Metrics
    dialog = QDialog(host)
    dialog.setWindowTitle('商品经营策略影响摘要')
    dialog.setObjectName('productStrategyImpact')
    layout = QVBoxLayout(dialog)
    def panel(kind, cards_data, note, fields, widths, values):
        from PySide6.QtWidgets import QWidget
        page = QWidget()
        content = QVBoxLayout(page)
        cards = Metrics(tuple(cards_data), '本次已完成门店')
        cards.set(cards_data)
        content.addWidget(cards)
        content.addWidget(Brief(note))
        table, _ = grid(page, fields, values)
        table.setObjectName('productStrategyImpact'+kind)
        set_widths(table, widths)
        content.addWidget(table, 1)
        return page

    def guarantees():
        return panel('Table', {'下限命中':overall['hits'], '提高库存目标':overall['raised'],
                       '理论追加货值':f"¥{overall['extra_value']:,.2f}", '自动追加货值':f"¥{overall['arranged_value']:,.2f}",
                       '未满足／待核':overall['unmet']},
                     '自动追加取自实际预算安排。拟签发量包含已应用的人工调整。',
                     ('门店','命中组合','提高目标','额外需求组合','额外理论量','额外理论货值','自动追加量',
                      '自动追加货值','预算未满足货值','拟签发量','拟签发货值','未满足／待核','未满足原因'),
                     (145,78,78,108,98,115,100,113,124,106,108,112,240), rows)

    def limits():
        columns = (('ceilings','命中上限'),('reduced','理论减量组合'),('theoretical_cut','理论需求减量'),
                   ('theoretical_cut_value','理论减量货值'),('candidate_cut','可安排候选减量'),
                   ('over','库存已超上限'),('carton','箱规阻断'),('stop','停止补货'),('conflicts','冲突'),
                   ('capped_automatic','自动安排数量'),('capped_automatic_value','自动安排货值'),
                   ('manual','人工超限组合'),('manual_delta','人工调整数量'),('manual_delta_value','人工调整货值'),
                   ('capped_final','最终拟签发数'),('capped_final_value','最终拟签发货值'))
        def amounts(value):
            return [value.get(key,0) for key,_ in columns]
        values = [('合计', *amounts(overall))] + [(host.states[code]['name'], *amounts(value))
                                               for code,value in data.items() if value]
        return panel('Limits', {'上限命中':overall['ceilings'], '理论减量组合':overall['reduced'],
                                '库存已超上限':overall['over'], '箱规阻断':overall['carton'],
                                '停止补货':overall['stop'], '人工超限':overall['manual']},
                     '减量货值按当时基本售价估算。自动安排含箱规和预算。人工调整以自动数量为基准。数量按各商品库存单位合计。',
                     ('门店',*(title for _,title in columns)), (145,*(116 for _ in columns)), values)

    tabs = Tabs(dialog, (('库存保障',guarantees),('库存限制',limits)))
    layout.addWidget(tabs, 1)
    tabs.show_page('库存限制' if overall['ceilings'] else '库存保障')
    close = QPushButton('关闭')
    close.clicked.connect(dialog.reject)
    layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
    fit_dialog(dialog, 1460, 550)
    dialog.exec()
