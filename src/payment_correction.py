"""Read the execution facts affected by a proposed payment correction."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3

from aoxiang_preview_scope import existing_tasks
from analytics_identifiers import external
from lifecycle_facts import current
from runtime_support import checkpoint
from work_repository import read_connection

HEADERS = ('仓单', '原付款', '拟保存付款', '原采购及状态', '采购数量／货值', '已保存实收',
           '实付与采购差额', '后续动作')
PREVIEW = '尚无上传授权，按有效付款重新核对预览'
UNKNOWN = '沿原任务核对上传结果，等待平台确认后再处理差额'
LINKED = '核对原采购与实际收货。数量或商品变化时先核实原单和差额'


def totals(document):
    if not document:
        return None, None
    rows = document['payload']['rows']
    def add(field):
        values = [row.get(field) for row in rows]
        return sum((Decimal(str(v)) for v in values), Decimal(0)) if values and all(v is not None for v in values) else None
    currencies = {row.get('currency') for row in rows if row.get('amount') is not None}
    return add('base_quantity'), add('amount') if currencies == {'CNY'} else None


def show_pair(values):
    qty, amount = values
    return f'{qty if qty is not None else "待核"} ／ '+(f'¥{amount:,.2f}' if amount is not None else '待核')


def money(value):
    return Decimal(str(value)) if value not in (None, '') else None


def collect(path, entries, cancel=None):
    entries = [entry for entry in entries if entry['stage']=='payment' and entry.get('changed') and entry.get('expected')]
    if not entries:
        return []
    heads = [entry['head'] for entry in entries]
    try:
        tasks = existing_tasks(path, Path(path).parent/'aoxiang', heads, cancel=cancel)
        bound = external(path, heads, cancel, tracking=True, quantity=True)
    except (sqlite3.Error, OSError, ValueError, KeyError):
        return [{'head':h, 'batch':None, 'linked':False, 'values':(
            h['number'], '待核', '待核', '原采购记录读取待核', '待核', '待核', '待核', UNKNOWN)} for h in heads]
    values = []
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        for entry in entries:
            checkpoint(cancel)
            head = entry['head']
            task = tasks.get((head['oid'], head['warehouse']), {})
            purchases = bound[head['number']]
            if not purchases and not task:
                continue
            before = current(db, head, 'payment', entry['expected'], include_superseded=True)
            receipt = current(db, head, 'receipt', include_superseded=True)
            new = totals(entry)
            candidates = purchases or [None]
            before_pending = bool(before and before['payload'].get('pending'))
            after_pending = bool(entry['payload'].get('pending'))
            original = show_pair(totals(before)) + ('（仅留存待核）' if before_pending else '')
            after = f"V{entry['expected']+1:03d} · {show_pair(new)}" + ('（仅留存待核）' if after_pending else '')
            received = (f"V{receipt['version']:03d} · {show_pair(totals(receipt))}" if receipt else '尚无本机实收')
            for item in candidates:
                link = item or {}
                number = link.get('number') or task.get('order_id')
                prior = money(link.get('quantity')), money(link.get('amount'))
                if number:
                    reference = f"{number} · {link.get('status') or '平台状态待核'}"
                    action = LINKED
                elif task.get('state') != 'blocked' and task.get('task_kind') != 'upload' and (task.get('purchase_state') == 'PREPARED'
                        or task.get('task_kind') == 'prepare' and not task.get('purchase_state')) and not purchases:
                    reference, action = '原采购预览', PREVIEW
                else:
                    reference, action = task.get('message') or '原采购已受理待核', UNKNOWN
                source_version = link.get('payment_version')
                if source_version:
                    reference += f' · 采购采用付款 V{source_version:03d}'
                diff = tuple(a-b if a is not None and b is not None else None for a,b in zip(new, prior))
                values.append({'head':head, 'batch':task.get('batch'), 'linked':bool(number), 'values':(
                    head['number'], f"V{entry['expected']:03d} · {original}", after, reference,
                    show_pair(prior), received, show_pair(diff) + ('（待核）' if after_pending else ''), action)})
    return values


def present(parent, review, effects, host):
    if not effects:
        return
    from readable_ui import details
    from ui_controls import button, label
    caption = f"本次付款更正涉及 {len({row['head']['number'] for row in effects})} 张有原采购记录的仓单"
    review.layout().insertWidget(1, label(caption, 'section'))
    review.layout().insertWidget(2, button('核对原采购、实收与更正差额', lambda: details(
        parent, '付款更正影响', HEADERS, [row['values'] for row in effects],
        '按原采购及最新付款核对金额、数量和实收。所列采购与实收采用留存证据。')))
    batches = {row['batch'] for row in effects if row['batch']}
    if len(batches) == 1:
        only = next(iter(batches))
        review.layout().insertWidget(3, button('打开对应原采购批次', lambda: host.aoxiang_workflows.open_queue(only)))
    elif all(row['linked'] for row in effects):
        from aoxiang_workflow_ui import open_receipt_selection
        heads = {row['head']['number']:row['head'] for row in effects}
        review.layout().insertWidget(3, button('打开原采购与实收', lambda: open_receipt_selection(parent, host, list(heads.values()))))
