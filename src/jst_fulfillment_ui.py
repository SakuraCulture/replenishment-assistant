"""Display the original order payment candidate for human confirmation."""
from decimal import Decimal, ROUND_HALF_UP

from business_ui import run
from lifecycle_ui import Review, commit
from ui_controls import button, label
import jst_fulfillment as service


class OriginalPaymentReview(Review):
    """Compare against the confirmed allocation, leaving the source plan untouched."""

    def compare(self, overview, plan):
        self.payment_lines = {}
        self.payment_differences = set()
        names = {(p['head']['number'], sku): row.get('name') for p in plan['plans']
                 for sku, row in p['payload']['basis'].get('products',{}).items()}
        for order in overview:
            h = order['head']
            number = h['number']
            # The manual-binding path can contain a changed SKU or quantity.
            # Use the retained XLS order, never an inferred platform quantity.
            local = {sku:(Decimal(str(q)), (Decimal(str(q))*Decimal(str(price))).quantize(
                              Decimal('0.01'), rounding=ROUND_HALF_UP))
                     for sku, q, price in order['allocated_lines']}
            platform = {r['sku']:r for r in order['rows']}
            for sku in local.keys() | platform.keys():
                item = platform.get(sku, {})
                allocated, expected = local.get(sku, (None,None))
                paid = Decimal(str(item['quantity'])) if item.get('quantity') is not None else None
                amount = Decimal(str(item['amount'])) if item.get('amount') is not None else None
                if allocated != paid or expected != amount:
                    self.payment_differences.add((number,sku))
                self.payment_lines[number,sku] = (
                    order.get('shop') or h.get('name') or h['store'], h['warehouse'],
                    item.get('name') or names.get((number,sku)) or sku,
                    allocated,paid,expected,amount,order['internal'])
        # A replacement bound by hand may omit an original SKU from both the
        # current payment and the upstream comparison. Keep it visible only.
        listed = {(r[0],r[2]) for r in self.all_rows}
        for number, sku in sorted(self.payment_lines.keys()-listed):
            product = self.payment_lines[number,sku][2]
            self.all_rows.append([number,'',sku,product,None,None,None,'本次付款单未列出',
                                  None,None,'门店付款单'])
        self.model.headers = ['店铺','仓','商品名称','实配量','平台量','数量差','商品金额','金额差',
                              '商品编码','实配金额','内部单号','补货单号','上游需求','与需求差','处理说明','上次保存量']
        # ReviewRows keeps a full, fixed display for paging. Switch the
        # backing rows with the headers before any selection or repaint.
        self.model.replace(self.display_rows(self.all_rows))
        self.review_tabs.setTabText(0, '实配与付款')
        self.category.addItem('实配与付款差异')
        self.category.setItemText(self.category.findText('数量变化'),'与上游需求有变化')
        self.search.setPlaceholderText('搜索店铺、商品、内部单号或补货单号')
        self.stage_filter.hide()
        self.filter_rows()
        self.table.reading_controller.apply()

    def display_rows(self, rows):
        if not hasattr(self,'payment_lines'):
            return super().display_rows(rows)
        from fulfillment_layout import quantity
        def money(value):
            return f'{value:,.2f}' if value is not None else '—'
        result = []
        for number, _, sku, name, upstream, _, delta, note, saved, _, _ in rows:
            key = (number,sku)
            entry = self.payment_lines.get(key)
            if entry:
                shop,wh,product,allocated,paid,expected,amount,internal = entry
                if paid is None or allocated is None:
                    diff = '待核'
                    note = '原单未列此款' if paid is None else '原分配未列此款'
                else:
                    diff = quantity(paid-allocated)
                cost_diff = money(amount-expected) if None not in (amount,expected) else '待核'
                result.append([shop,wh,product,quantity(allocated),quantity(paid),diff,money(amount),cost_diff,
                               sku,money(expected),internal,number,quantity(upstream),quantity(delta),note,quantity(saved)])
            else:
                result.append(['—','—',name or sku,'—','—','—','—','—',sku,'—','—',number,quantity(upstream),
                               quantity(delta),note or '本次无分配',quantity(saved)])
        return result

    def filter_rows(self):
        kind = self.category.currentText()
        if kind not in ('实配与付款差异','与上游需求有变化'):
            return super().filter_rows()
        def matches(row):
            if self.scope_numbers is not None and row[0] not in self.scope_numbers:
                return False
            if kind == '实配与付款差异':
                return (row[0], row[2]) in self.payment_differences
            return row[6] is not None and Decimal(str(row[6])) != 0

        positions = (i for i, row in enumerate(self.all_rows) if matches(row))
        self.model.select(positions, self.search.text())
        self.view_scope.setText(f'当前查看 {len(self.model.indices)} / {len(self.all_rows)} 行。确认保存范围仍为本批全部 {self.review_count} 份。')


def make_review(parent, plan, overview):
    compare = bool(overview) and all(row.get('native_order') and row.get('allocated_lines') for row in overview)
    dialog = (OriginalPaymentReview if compare else Review)(parent, plan, show_source_notices=False)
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
    if compare:
        dialog.compare(overview,plan)
        def total(field):
            values = [(o.get('totals') or {}).get(field) for o in overview]
            if any(v is None for v in values):
                return '待核'
            return f'¥{sum(Decimal(str(v)) for v in values):,.2f}'
        title = f"{len(overview)} 张仓单 · 平台应付 {total('payable')}    商品 ¥{amount:,.2f}    运费 {total('freight')}"
    else:
        title = f'{len(overview)} 单待核对 · 商品金额 {amount:,.2f} 元。付款须由业务确认。'
    dialog.payment_total = label(title,'section')
    dialog.layout().insertWidget(0, dialog.payment_total)
    for row in dialog.all_rows:
        for index in (4,5,6,8,9):
            if row[index] is not None:row[index]=format(Decimal(str(row[index])),'f')
    dialog.filter_rows()
    dialog.complete.setText(f'已核对本批全部 {len(overview)} 张的商品、数量、金额及运费，确认已实际付款（含筛选外明细）。')
    dialog.save.setText(f'人工确认付款并保存全部 {len(overview)} 张')
    for signal in (dialog.category.currentIndexChanged,dialog.search.textChanged,dialog.scope_tree.currentItemChanged):
        signal.connect(lambda *_:dialog.complete.setChecked(False))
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
    if compare:
        n = len(dialog.payment_differences)
        note = f'有 {n} 行数量或金额存在差异，请筛选“实配与付款差异”逐款核对。' if n else '实配与平台逐款数量、金额一致。'
        dialog.payment_status = label(note+'  差额按平台减实配计算，仓缺另看“与需求差”。请核实已实际付款。','section' if n else 'muted')
        dialog.layout().insertWidget(1,dialog.payment_status)
    else:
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


def fetch_payment_scope(path, keys, owner, progress, cancel, *, skipped=()):
    from jst_fulfillment_jobs import waiting_review
    ready = set(waiting_review(path, include_paid=True))
    missing = [key for key in keys if key not in ready]
    rows = service.run_order_payment(path, missing, owner, progress, cancel, queued=True) if missing else []
    ready.update(row['online'] for row in rows if row['state']=='READY')
    selected = [key for key in keys if key in ready]
    match = sum(row['state']=='MATCHES_PAYMENT' for row in rows)
    blocked = [row for row in rows if row['state'] not in ('READY','MATCHES_PAYMENT')]
    review = service.prepare_review(path, selected, progress, cancel, blocked=blocked) if selected else None
    return {'ready': [g['online'] for g in review[0]['jst_fulfillment']] if review else [],
            'matched': match, 'blocked': [*blocked,*skipped], 'review': review}


def queue_payment_pull(parent, host, keys, *, on_saved=None,skipped=()):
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
    review_key = ('review-paid-orders', tuple(sorted(selected)))
    if review_key in center.views:
        return center.show_view(review_key, lambda: None)
    path, original = host.work_repository.path, {}
    before = review_context(host)
    owner = manager(host).session

    def retry():
        failed = tuple(row['online'] for row in original.get('blocked', ()) if row.get('online') in selected)
        if failed:
            queue_payment_pull(host, host, failed, on_saved=on_saved)
        else:
            open_result()

    def open_result():
        rows = original.get('blocked', ())
        if original.get('ready'):
            # Re-read the retained evidence, never re-open a cached copy of a
            # payment decision that another window may already have saved.
            return open_ready_payment(host, original['ready'], on_saved=on_saved)
        elif rows:
            show_rows(host, '原单付款资料待核', ['原任务','处理提示'],
                      [[row['online'],row.get('message','')] for row in rows])

    def state(result):
        ready, matched, blocked = len(result['ready']), result['matched'], len(result['blocked'])
        summary = f'{ready} 单待确认付款 · {matched} 单沿用已确认事实 · {blocked} 单待核'
        return ('PARTIAL' if (ready or matched) and blocked else 'REVIEW' if ready or blocked else 'COMPLETE', summary)

    def ready(result):
        original.update({key:result[key] for key in ('ready','blocked')})
        if result.get('review'):
            show_current_payment(host, result['ready'], result['review'], on_saved, before, parent,
                                 blocked=result.get('blocked', ()))

    from functools import partial
    task = partial(fetch_payment_scope, skipped=tuple(skipped)) if skipped else fetch_payment_scope
    return center.submit(task, (path, selected, owner), '核对聚水潭原单付款资料',
                         scope=f'{len(selected)} 张原仓单', route=open_result, recover=retry,
                         outcome=state, success=ready, key=('jst-payment-read', tuple(sorted(selected))), jst_online=selected)


def verify_and_commit(path, plan, guards, owner, progress, cancel):
    from order_lifecycle import commit as save
    if guards:
        service.verify_order_before_commit(path, guards, owner, progress, cancel, queued=True)
    return save(path, dict(plan, continue_purchase=True), progress=progress, cancel=cancel)


def recheck_shipped_payments(path, heads, owner, progress, cancel):
    """Use the ordinary readback guard, now against the committed version."""
    from contextlib import closing
    from jst_shipping import read
    from lifecycle_store import latest_version
    from order_keys import warehouse_revision
    from work_repository import read_connection

    selected = []
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        shipment = read(db, {h['oid'] for h in heads}, cancel)
        for h in heads:
            latest = shipment.get(warehouse_revision(h)) or {}
            basis = h['preview_payment']
            if not latest.get('observed') or not latest.get('online') or latest.get('payment_lock') == basis:
                continue
            if latest['online'] != h.get('payment_online'):
                continue
            if tuple(latest_version(db,h,'payment',effective=True) or ()) == (basis['version'],basis['digest']):
                selected.append(latest['online'])
    if not selected:
        return []
    return service.run_order_payment(path, selected, owner, progress, cancel, queued=True)


def follow_saved_payment(host, heads):
    if not any(h.get('payment_online') for h in heads) or host.closing:
        return
    try:
        return queue_shipping_check(host, heads)
    except Exception:
        # A helper read must never hide a committed payment. The purchase
        # preflight independently enforces its original-order lock.
        import logging
        logging.exception('实付已保存，原发货单核对待继续')
        host.production_tasks.notice('实付已保存','原发货单尚未核对，请在付款采购中核对原单，无需重新付款。')


def queue_shipping_check(host, heads):
    from catalog_session_ui import manager
    from daily_purchase_continuity import request_key

    def refresh(rows):
        if not rows or host.closing:
            return
        host.home_tasks.invalidate()
        host.home_console.read_metadata()
        if page := host.fulfillment.pages.get('payment'):
            page.query(keep_page=True)

    def outcome(rows):
        pending = sum(r['state'] != 'MATCHES_PAYMENT' for r in rows)
        if pending:
            return 'REVIEW', f'实付已保存 · {pending} 张原单需核对，勿重复付款'
        return 'COMPLETE', f'实付已保存 · 已核对 {len(rows)} 张发货中的原单' if rows else '实付已保存'

    return host.production_tasks.submit(recheck_shipped_payments,
        (host.work_repository.path, heads, manager(host).session), '核对本次实付版本',
        key=('recheck-paid',request_key(heads)), scope=f'{len(heads)} 张仓单',
        resources=(('paid-continuation',request_key(heads)),),
        route=lambda:host.fulfillment.open_handoff('payment', heads), success=refresh, outcome=outcome,
        order_refs=[(h['oid'],h['warehouse']) for h in heads])


def review_context(host):
    return host.sections.currentIndex(), host.fulfillment.current


def show_current_payment(host, keys, prepared, on_saved, before, requester, *, blocked=()):
    """An explicit review opens in place. A background refresh cannot steal focus."""
    from PySide6.QtWidgets import QApplication
    center = host.production_tasks
    if host.closing or center.closing:
        return
    focus = QApplication.focusWidget()
    if (before != review_context(host) or QApplication.activeModalWidget()
            or (focus and (focus.window() not in (host, requester)
                           or focus.inherits('QLineEdit') or focus.inherits('QAbstractSpinBox')
                           or focus.inherits('QTextEdit')))):
        center.notice('付款资料已就绪', '保留当前操作，可在首页或原作业核对本批实付。')
        return
    key = ('review-paid-orders', tuple(sorted(keys)))

    def review_dialog():
        dialog = make_review(host, *prepared)
        excluded = blocked or prepared[0].get('blocked', ())
        if excluded:
            dialog.payment_total.setText(dialog.payment_total.text() +
                                         f" · 另 {len(excluded)} 张待核，不在本次保存范围")
            dialog.payment_total.setToolTip('\n'.join((r.get('number') or r['online']) + ' · ' + r.get('message','') for r in excluded))
        dialog.accepted.connect(lambda:submit_payment(host, prepared, on_saved))
        return dialog

    return center.show_view(key, review_dialog)


def open_ready_payment(host, keys, *, on_saved=None):
    """Use the retained platform reads, with an explicit human review before any save."""
    center = host.production_tasks
    keys = tuple(dict.fromkeys(keys))
    key = ('review-paid-orders', tuple(sorted(keys)))
    if not keys or host.closing:
        return
    if key in center.views:
        return center.show_view(key, lambda: None)
    before = review_context(host)

    def show(prepared):
        show_current_payment(host, keys, prepared, on_saved, before, host)

    return center.submit(service.prepare_review, (host.work_repository.path, keys), '整理本批已核实的商品和金额',
                         scope=f'{len(keys)} 张仓单', key=key, jst_online=keys, success=show,
                         route=lambda:open_ready_payment(host,keys,on_saved=on_saved),
                         recover=lambda:host.fulfillment.open_handoff('payment', [
                             h for h in (host.home_tasks.data or {}).get('heads', ())
                             if (h['oid'],h['warehouse']) in {r['ref'] for r in host.home_console.metadata.get(
                                 'platform', ((),()))[0] if r['online'] in keys}]))


def present_payment(host, prepared, on_saved):
    plan, overview = prepared
    dialog = make_review(host, plan, overview)
    try:
        if not dialog.exec():
            return
    finally:
        dialog.deleteLater()
    return submit_payment(host, prepared, on_saved)


def submit_payment(host, prepared, on_saved):
    from catalog_session_ui import manager
    plan, overview = prepared
    guards = [guard for guard,row in zip(plan['jst_fulfillment'],overview) if row.get('native_order')]
    keys = tuple(r['online'] for r in plan['jst_fulfillment'])

    def saved(receipt):
        if host.closing:
            return
        from production_tasks import resolve_review
        resolve_review(host.production_tasks, 'jst-payment-read', keys, '本批实付已保存。后续采购预览单独处理。')
        if guards and getattr(host,'home_console',None):
            from aoxiang_preview_scope import payment_heads
            follow_saved_payment(host, payment_heads(receipt))
        if on_saved:
            on_saved(receipt)
        else:
            host.fulfillment.get_page('payment').imported(receipt)
        if getattr(host,'home_console',None):
            host.home_console.read_metadata()

    def recover():
        from lifecycle_recovery_ui import show
        receipt = show(host, host, [row['head'] for row in overview], 'payment')
        if receipt:
            saved(receipt)

    return host.production_tasks.submit(verify_and_commit, (host.work_repository.path, plan, guards, manager(host).session),
                                        '核验并保存已确认付款', scope=f'{len(overview)} 张原仓单',
                                        route=lambda:host.show_section(3), recover=recover, success=saved,
                                        key=('save-paid-orders',tuple(sorted(keys))), jst_online=keys,
                                        outcome=lambda rows:('COMPLETE',f'已保存 {len(rows)} 张实付，采购预览另行准备'))
