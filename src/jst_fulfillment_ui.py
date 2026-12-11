"""Display the original order payment candidate for human confirmation."""
from decimal import Decimal

from business_ui import run
from lifecycle_ui import Review, commit
from ui_controls import button, label
import jst_fulfillment as service


def make_review(parent, plan, overview):
    dialog = Review(parent, plan, show_source_notices=False)
    native = any(row.get('native_order') for row in overview)
    dialog.setWindowTitle('等待人工确认付款')
    heads = {row['head']['number']: row for row in overview}
    if native:
        dialog.overview_model.headers += ['付款来源','本地分配量','平台数量','本地分配金额','商品金额','商品金额差','运费','平台应付']
        show_previous = any(row.get('previous_payment') for row in overview)
        if show_previous:
            dialog.overview_model.headers += ['已确认付款版本','已确认数量','已确认商品金额','与原付款差异款数']
        values = []
        for row in dialog.overview_model.rows:
            entry = heads[row[0]]
            totals = entry.get('totals') or {}
            difference = Decimal(entry['amount']) - Decimal(entry['allocated_amount'])
            displayed = row + [entry['source'],entry['ordered'],entry['quantity'],entry['allocated_amount'],
                               entry['amount'],f'{difference:+.2f}',totals.get('freight'),totals.get('payable')]
            if show_previous:
                previous = entry.get('previous_payment')
                displayed += [f"V{previous['version']:03d}",previous['quantity'],previous['amount'],previous['changed_skus']] if previous else [None]*4
            values.append(displayed)
        dialog.overview_model.replace(values)
    else:
        dialog.overview_model.headers += ['原下单数量', '实配数量', '实配商品金额（元）']
        dialog.overview_model.replace([row + [heads[row[0]]['ordered'], heads[row[0]]['quantity'], heads[row[0]]['amount']]
                                      for row in dialog.overview_model.rows])
    dialog.overview.clicked.disconnect(dialog.select_order)
    def select_order(index):
        dialog.scope_tree.setCurrentItem(dialog.scope_tree.topLevelItem(0))
        dialog.search.setText(dialog.overview_model.rows[dialog.overview_model.indices[index.row()]][0])
    dialog.overview.clicked.connect(select_order)
    amount=sum((Decimal(row['amount']) for row in overview),Decimal(0))
    dialog.layout().insertWidget(0, label(f'{len(overview)} 单待核对 · 商品金额 {amount:,.2f} 元。付款须由业务确认。', 'section'))
    for row in dialog.all_rows:
        for index in (4,5,6,8,9):
            if row[index] is not None:row[index]=format(Decimal(str(row[index])),'f')
    dialog.filter_rows()
    dialog.complete.setText('我已核对原单、商品数量、金额及运费，并确认已实际付款。')
    dialog.save.setText('人工确认付款并保存')
    def differences():
        from readable_ui import details
        rows = []
        for entry in overview:
            for row in entry['rows']:
                allocated = row.get('allocated_amount')
                rows.append([entry['head']['number'], row['sku'], row['name'], row['ordered'], row['quantity'],
                             str(Decimal(row['quantity']) - Decimal(row['ordered'])), allocated, row['price'], row['amount'],
                             f"{Decimal(row['amount'])-Decimal(allocated):+.2f}" if allocated is not None else None])
        details(dialog, '本地分配与付款资料的逐商品对照',
                ['补货单号','商品编码','商品名称','本地分配量','平台数量','数量差',
                 '本地分配金额','成交单价','商品金额','金额差'], rows)
    dialog.layout().insertWidget(1, button('查看逐商品数量和金额差异', differences))
    return dialog


def review(parent, host, keys):
    path = host.work_repository.path
    plan, overview = run(parent, service.prepare_review, (path, keys), '按原单准备付款核对')
    dialog = make_review(parent, plan, overview)
    try:
        if not dialog.exec():
            return None
        guards = [guard for guard,row in zip(plan['jst_fulfillment'],overview) if row.get('native_order')]
        if guards:
            from catalog_session_ui import manager
            run(parent, service.verify_order_before_commit, (path, guards, manager(host).session), '保存前核对聚水潭原单')
        return commit(parent, host, plan)
    finally:
        dialog.deleteLater()


def pull_and_review(parent, host, keys):
    # Opening a completed candidate must not create another native export.
    from jst_fulfillment_jobs import waiting_review
    ready = set(waiting_review(host.work_repository.path, include_paid=True))
    missing = [key for key in dict.fromkeys(keys) if key not in ready]
    if not missing:
        return review(parent, host, keys)
    from catalog_session_ui import manager
    result = run(parent, service.run_order_payment, (host.work_repository.path, missing, manager(host).session), '按原单补取付款资料')
    matched = [r['message'] for r in result if r['state'] == 'MATCHES_PAYMENT']
    if matched:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(parent,'已核对原单付款','\n'.join(matched))
    blocked = [r for r in result if r['state'] not in ('READY','MATCHES_PAYMENT')]
    if blocked:
        raise ValueError('\n'.join(r['online'] + '：' + r['message'] for r in blocked)
                         + '\n已准备的原件保留。本批未确认付款，可仅勾选准备完成的原单继续核对。')
    ready.update(r['online'] for r in result if r['state'] == 'READY')
    pending = [key for key in dict.fromkeys(keys) if key in ready]
    return review(parent, host, pending) if pending else None


def fetch_payment_scope(path, keys, owner, progress, cancel):
    from jst_fulfillment_jobs import waiting_review
    ready = set(waiting_review(path, include_paid=True))
    missing = [key for key in keys if key not in ready]
    rows = service.run_order_payment(path, missing, owner, progress, cancel, queued=True) if missing else []
    ready.update(row['online'] for row in rows if row['state']=='READY')
    selected = [key for key in keys if key in ready]
    match = sum(row['state']=='MATCHES_PAYMENT' for row in rows)
    blocked = [row for row in rows if row['state'] not in ('READY','MATCHES_PAYMENT')]
    return {'ready': selected, 'matched': match, 'blocked': blocked,
            'review': service.prepare_review(path, selected, progress=progress, cancel=cancel) if selected else None}


def queue_payment_pull(parent, host, keys, *, on_saved=None):
    center = getattr(host, 'production_tasks', None)
    if center is None:
        receipt = pull_and_review(parent, host, keys)
        if receipt and on_saved:
            on_saved(receipt)
        return
    from catalog_session_ui import manager
    from interaction_ui import show_rows

    selected = tuple(dict.fromkeys(keys))
    if not selected:
        raise ValueError('所选范围暂没有可核对的聚水潭原单，请查看订单依据')
    path, original = host.work_repository.path, {}
    owner = manager(host).session

    def retry():
        failed = tuple(row['online'] for row in original.get('blocked', ())) or selected
        queue_payment_pull(host, host, failed, on_saved=on_saved)

    def open_result():
        rows = original.get('blocked', ())
        if original.get('review'):
            present_payment(host, original['review'], on_saved)
        elif rows:
            show_rows(host, '原单付款资料待核', ['原任务','处理提示'],
                      [[row['online'],row.get('message','')] for row in rows])

    def state(result):
        ready, matched, blocked = len(result['ready']), result['matched'], len(result['blocked'])
        summary = f'{ready} 单待确认付款 · {matched} 单沿用已确认事实 · {blocked} 单待核'
        return ('PARTIAL' if (ready or matched) and blocked else 'REVIEW' if ready or blocked else 'COMPLETE', summary)

    return center.submit(fetch_payment_scope, (path, selected, owner), '核对聚水潭原单付款资料',
                         scope=f'{len(selected)} 张原仓单', route=open_result, recover=retry,
                         outcome=state, success=original.update, key=('jst-payment-read', selected))


def verify_and_commit(path, plan, guards, owner, progress, cancel):
    from order_lifecycle import commit as save
    if guards:
        service.verify_order_before_commit(path, guards, owner, progress, cancel, queued=True)
    return save(path, plan, progress=progress, cancel=cancel)


def present_payment(host, prepared, on_saved):
    from catalog_session_ui import manager
    plan, overview = prepared
    dialog = make_review(host, plan, overview)
    try:
        if not dialog.exec():
            return
    finally:
        dialog.deleteLater()
    guards = [guard for guard,row in zip(plan['jst_fulfillment'],overview) if row.get('native_order')]

    def recover():
        from lifecycle_recovery_ui import show
        receipt = show(host, host, [row['head'] for row in overview], 'payment')
        if receipt and on_saved:
            on_saved(receipt)

    host.production_tasks.submit(verify_and_commit, (host.work_repository.path, plan, guards, manager(host).session),
                                 '核验并保存已确认付款', scope=f'{len(overview)} 张原仓单',
                                 route=lambda:host.show_section(3), recover=recover, success=on_saved)
