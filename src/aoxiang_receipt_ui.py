"""Focused, local-first receipt status and safe native-file synchronization."""
import json
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QVBoxLayout, QHBoxLayout, QComboBox, QLineEdit, QProgressBar, QHeaderView, QDialog, QFormLayout
from aoxiang_client import ProcessClient
from aoxiang_directory import Directory
from aoxiang_receipts import checked_json, existing_receipt, synchronize, verify_acknowledgement
from aoxiang_receipt_scope import assess, formal_receipt_exists, review_stamp
from aoxiang_purchase_tasks import inspect_basis
from aoxiang_ui_common import ComponentDialog, component_root, show_modal
from business_ui import grid
from ui_controls import button, label

STATES = {'IDLE': '等待下一次查询', 'RUNNING': '正在同步平台资料', 'PAUSED': '已停止，可继续原任务',
          'NEEDS_REVIEW': '资料待核或下载未完成', 'READY': '完整终态已验收，待保存正式实收', 'SYNCED': '正式实收已保存',
          'VOIDED':'平台已作废，常规同步已停止；不生成实收', 'VOIDED_REVIEW':'平台已作废，但存在实收或状态冲突，请人工处理'}
PHASES = {'PURCHASE_RUNNING': '核对指定采购单查询范围', 'INTENT_RECORDED': '记录原生导出任务',
          'ACCEPTED': '平台已受理导出，等待生成', 'SAVED': '原文件已下载并校验',
          'PURCHASE_COMPLETE': '主单与明细已保存', 'PURCHASE_EMPTY': '未查到指定采购单'}


def display_time(value):
    if not value:
        return '—'
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            return value
        return stamp.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return str(value)


class ReceiptDialog(ComponentDialog):
    def __init__(self, parent, host, head, *, client_factory=ProcessClient, focus=None, queued=False):
        super().__init__(parent)
        self.host, self.head = host, head
        self.focus = focus
        self.queued = queued
        self.registration = None
        if queued:
            manager = getattr(host,'aoxiang_workflows',None)
            if hasattr(manager,'receipt_progress'):
                manager.receipt_progress.connect(self.queue_changed)
            if hasattr(getattr(host,'production_tasks',None),'changed'):
                host.production_tasks.changed.connect(self.registration_changed)
        self.folder = Path(host.repository.folder) / 'aoxiang'
        if queued:
            self.init_client(host, client_factory, control_only=True)
        else:
            self.init_client(host, client_factory)
        self.started = False
        self.worker = None
        self._closing = self._can_close = self._close_done = False
        self.records, self.current = [], None
        self.configuration = self.suppliers = None
        self.pending_save = self.local_saving = False
        self.payment_review = None
        self.posted_receipt = None
        self.correction_block = None
        self.local_cancel = threading.Event()
        self.poll = QTimer(self)
        self.poll.setInterval(1000)
        self.poll.timeout.connect(self.refresh_current)
        self.setWindowTitle('翱象收货 · ' + head['number'])
        self.resize(1080, 740)
        v = QVBoxLayout(self)
        v.addWidget(label(head['name'] + ' · ' + head['warehouse'] + ' · ' + head['number'], 'section'))
        v.addWidget(label('按已关联采购单同步。已完成即停止常规监控；实收完整校验后自动保存，原付款和签发不变。', 'muted'))
        self.summary = label('正在读取本地已关联采购单…')
        self.summary.setWordWrap(True)
        v.addWidget(self.summary)
        row = QHBoxLayout()
        self.orders = QComboBox()
        self.orders.currentIndexChanged.connect(self.select_record)
        row.addWidget(self.orders, 1)
        self.reload_btn = button('刷新本地记录', self.load)
        row.addWidget(self.reload_btn)
        v.addLayout(row)
        search = QLineEdit()
        search.setPlaceholderText('筛选商品编码、名称或待核原因')
        v.addWidget(search)
        self.table, self.model = grid(self, ['商品编码', '商品名称', '基础单位', '采购数量', '实际入库数量', '数量差额', '入库金额（元）', '待核原因'])
        for column, width in enumerate((180, 140, 65, 80, 105, 80, 110)):
            self.table.setColumnWidth(column, width)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        from joined_filter_ui import business_grid
        business_grid('orders.ax.receipt',self,v,self.table,'原采购单商品 · 同步仍按原 PO')
        search.textChanged.connect(self.model.filter)
        v.addWidget(self.table, 1)
        self.note = label('打开本页只读取已保存记录；点击立即同步后才查询平台。空白实收显示“未知”，不当作0。')
        self.note.setWordWrap(True)
        v.addWidget(self.note)
        self.basis_note = label('尚未选择采购记录。', 'muted')
        self.basis_note.setWordWrap(True)
        v.addWidget(self.basis_note)
        row = QHBoxLayout()
        self.sync_btn = button('立即同步 / 继续原下载任务', self.start_sync, True)
        self.save_btn = button('重试保存已验收实收', self.retry_save)
        self.stop_btn = button('停止后续动作', self.stop)
        for b in (self.sync_btn, self.save_btn, self.stop_btn, button('关闭', self.close)):
            row.addWidget(b)
        v.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1)
        v.addWidget(self.bar)
        self.status = label('读取本地记录中…', 'muted')
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        self.update_buttons()
        QTimer.singleShot(0, self.load)

    def registration_changed(self):
        row = self.registration
        if row is None or row.worker or self._closing:
            return
        self.registration = None
        if row.state != 'COMPLETE':
            self.status.setText('同步登记未完成 · '+row.message)
        self.update_buttons()

    def queue_changed(self, keys):
        # Read the original receipt locally after background processing. Never
        # start a second download or apply the response to a different PO.
        key = self.orders.currentData()
        if not key or key not in keys or self._closing or not self.isVisible():
            return
        self.pending_read = key
        self.on_idle()

    def update_buttons(self):
        idle = not self.worker and not self._closing and self.registration is None
        active = bool((self.current or {}).get('active'))
        state = (self.current or {}).get('state')
        self.save_btn.setText('补发原实收确认' if self.posted_receipt else
                              '人工核对并保存原采购实收' if self.payment_review else '重试保存已验收实收')
        self.sync_btn.setEnabled(idle and not active and bool(self.current) and state not in ('READY', 'SYNCED', 'VOIDED', 'VOIDED_REVIEW') and not self.head.get('deleted') and not self.correction_block)
        self.save_btn.setEnabled(idle and not active and state == 'READY' and not self.head.get('deleted') and (not self.correction_block or bool(self.posted_receipt)))
        self.stop_btn.setEnabled((idle and active) or (self.local_saving and not self.local_cancel.is_set()))
        self.reload_btn.setEnabled(idle and not active)
        self.orders.setEnabled(idle and not active)
        self.bar.setRange(0, 0 if self.worker or active else 1)
        if not self.worker and not active:
            self.bar.setValue(1 if state in ('READY', 'SYNCED') else 0)
            self.bar.setFormat(STATES.get(state, '尚无同步任务'))

    def load(self):
        def operation(_):
            self.ensure_client()
            configuration = self.client.request('configuration')
            records, offset = [], 0
            while True:
                page = self.client.request('purchase.list', offset=offset, limit=100)
                records.extend(r for r in page['items'] if r['state'] == 'BOUND' and all(r['basis'][k] == self.head[k] for k in ('number', 'store', 'warehouse')))
                offset += len(page['items'])
                if offset >= page['total'] or not page['items']:
                    break
            return configuration, Directory(self.folder).suppliers(), records
        self.run(operation, self.loaded)

    def loaded(self, data):
        self.configuration, self.suppliers, self.records = data
        self.orders.blockSignals(True)
        self.orders.clear()
        for r in self.records:
            self.orders.addItem('采购单 ' + r['binding']['orderId'], r['id'])
        tracking = self.head.get('platform_tracking') or {}
        ambiguous = 'receipt_binding' in tracking and not tracking['receipt_binding']
        index = self.orders.findData(self.focus) if self.focus else (0 if len(self.records)==1 and not ambiguous else -1)
        binding = tracking.get('receipt_binding')
        if (index >= 0 and binding and binding['purchase_id']==self.focus and
                self.records[index]['binding']['orderId'] != binding['orderId']):
            index = -1
        self.orders.setCurrentIndex(index)
        self.orders.blockSignals(False)
        self.current = None
        self.payment_review = None
        self.posted_receipt = None
        self.correction_block = None
        self.basis_note.setText('正在核对原采购依据与当前付款…' if self.records else '尚无已关联采购记录。')
        self.model.replace([])
        self.pending_read = None
        if index >= 0:
            # load's worker has not finished yet; defer the selected status call to on_idle.
            self.pending_read = self.records[index]['id']
        elif self.records:
            self.summary.setText('未找到指定的原采购记录，已停止自动选择。' if self.focus else '本仓单未能确定唯一采购记录。')
            self.basis_note.setText('请在上方按采购单号选择要核对的原采购。')
            self.status.setText('未选择采购单，未查询平台。')
        else:
            self.summary.setText('本单尚无已核验关联的翱象采购单。请先在翱象采购中核对原任务。')
            self.status.setText('未连接平台。')

    def select_record(self, index):
        if 0 <= index < len(self.records):
            self.focus = self.records[index]['id']
            self.current = None
            self.payment_review = None
            self.posted_receipt = None
            self.correction_block = None
            self.basis_note.setText('正在核对原采购依据与当前付款…')
            self.pending_read = self.records[index]['id']
            self.on_idle()

    def status_data(self, id, *, check_basis=False, acknowledged=None):
        record = self.client.request('receipt.status', purchase_id=id)
        original = next((r for r in self.records if r['id']==id),None)
        if (not original or record['scope']['orderId']!=original['binding']['orderId']
                or record.get('basis') not in (None,original['basis'])):
            raise ValueError('收货任务与所选原采购关联不同，请重新打开核对')
        record = {**record,'basis':original['basis']}
        if record['state']=='VOIDED' and formal_receipt_exists(self.host.work_repository.path,record['basis']):
            record=self.client.request('receipt.host_void_conflict',purchase_id=id,reason='本机已有正式收货记录，平台现已作废；保留原实收，需人工核对后续处理')
        path = self.host.work_repository.path
        local = assess(path,[{'key':id,'basis':record['basis']}])[id]
        context = self.folder / 'purchase-packages' / id / '本地任务索引.json'
        posted = None
        if (local['eligible'] or local.get('retain_receipt')) and record['state'] in ('READY','SYNCED'):
            posted = existing_receipt(path,local['head'],context,record)
        verified = record['state'] == 'SYNCED'
        if verified:
            verify_acknowledgement(record,*(acknowledged or (record,posted)))
            from special_native import remember_ack
            remember_ack(path,record)
        manager=getattr(self.host,'aoxiang_workflows',None)
        if manager:manager.store.observe_schedule(id,record,acknowledgement_verified=verified)
        manifest = record.get('manifest')
        observation = checked_json(manifest['file'],manifest['sha256']) if manifest and (
            not posted or Path(manifest['file']).is_file()) else None
        payment = None if record['state'] in ('SYNCED','VOIDED','VOIDED_REVIEW') else local.get('payment_review')
        blocked = local['reason'] if local.get('retain_receipt') else None
        state = {'payment_review':payment,'posted_receipt':posted if record['state']=='READY' else None,
                 'correction_block':blocked}
        if record['state']=='SYNCED':
            state['message']='原采购正式实收已保存。'
        elif posted:
            state['message']=f"正式实收 V{posted['version']:03d} 已入账，继续向原采购补发确认。"
        elif payment:
            state['message'] = (f"待人工核对 · 原付款 V{payment['original']['version']:03d} ¥{payment['old_amount']} · "
                                f"当前 V{payment['current']['version']:03d} ¥{payment['new_amount']} · "
                                f"差额 ¥{payment['difference']}")
        elif blocked:
            state['message']=blocked
        elif check_basis:
            try:
                package = json.loads(context.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                package = None
            state.update(inspect_basis(self.host.work_repository.path, package, self.client.request('configuration'), Directory(self.folder).suppliers()))
        return record, observation, state

    def on_idle(self):
        if self.worker or self._closing:
            return
        id = getattr(self, 'pending_read', None)
        if id:
            self.pending_read = None
            self.run(lambda _: self.status_data(id, check_basis=True), self.render)
        elif self.pending_save:
            self.pending_save = False
            self.save_receipt()

    def render(self, data):
        record, o = data[:2]
        if record['id'] != self.orders.currentData() or self.current and record['sequence'] < self.current['sequence']:
            return
        self.current = record
        if len(data)>2 and data[2] is not None:
            self.payment_review = data[2].get('payment_review')
            self.posted_receipt = data[2].get('posted_receipt')
            self.correction_block = data[2].get('correction_block')
            if data[2].get('message'):
                self.basis_note.setText(data[2]['message'])
        summary = record.get('summary') or {}
        self.summary.setText('采购单 ' + record['scope']['orderId'] + ' · ' + STATES.get(record['state'], record['state']) +
                             '\n平台状态：' + summary.get('status', '尚未查询') + ' · 最后观察：' + display_time(summary.get('observedAt')))
        note = (STATES[record['state']]+'；保留原签发和付款，不记收货0，不自动退款。') if record['state'] in ('VOIDED','VOIDED_REVIEW') else '已见“已完成”：常规监控已停止；最终实收任务单独保留。' if record['terminal'] else '尚未见“已完成”；已知入库值仅作进度观察，不提前记账。'
        if record.get('hostConflict'):note+='\n'+record['hostConflict']
        if self.posted_receipt:
            note+='\n已找到同一份原实收，继续操作只补发确认。'
        elif self.payment_review:
            note+='\n待人工核对。可继续查询原采购，取得完整实收后由业务核对差额并保存。'
        if record.get('error'):
            note += '\n' + record['error']['message']
            if o:note+=' · 保留最近成功的观察，数据可能滞后。'
        if o and not record.get('terminal'):
            if o['main'].get('status')=='部分入库':
                note='部分入库·未最终结算。'+note
            from receipt_progress import show,number
            qty=number(o['main'].get('quantity'))
            observed=number(o['main'].get('receivedQuantity'))
            if qty and observed is not None and not o.get('issues'):
                note+=f" 本采购单已入库 {show(observed)}/{show(qty)}，进度 {observed*100/qty:.1f}%。"
        if o and o['issues']:
            note += '\n' + '；'.join(dict.fromkeys(i['message'] for i in o['issues']))
        self.note.setText(note)
        rows = []
        for r in o['rows'] if o else []:
            known = r['receivedQuantity'] not in ('', None)
            try:
                delta = str(Decimal(r['receivedQuantity']) - Decimal(r['quantity'])) if known else '未知'
            except ArithmeticError:
                delta = '待核'
            rows.append([r['sku'], r['name'], r['unit'], r['quantity'], r['receivedQuantity'] if known else '未知', delta,
                         r['receivedAmount'] if r['receivedAmount'] not in ('', None) else '未知',
                         '；'.join(i['message'] for i in o['issues'] if i.get('sku') in (None, r['sku']))])
        self.model.replace(rows)
        stage = record.get('stage')
        self.status.setText(PHASES.get(stage, stage) or STATES.get(record['state'], record['state']))
        if record.get('active'):
            self.poll.start()
        else:
            self.poll.stop()
        self.update_buttons()

    def refresh_current(self):
        if self.worker or self._closing or not self.current:
            return
        id = self.current['id']
        def received(data):
            self.render(data)
            if not self.queued and self.current and self.current['state'] == 'READY' and not self._closing and not self.payment_review and (self.posted_receipt or not self.correction_block):
                self.pending_save = True
        self.run(lambda _: self.status_data(id), received)

    def start_sync(self):
        if not self.sync_btn.isEnabled() or not self.current:
            return
        id = self.current['id']
        if self.queued:
            from aoxiang_workflow_ui import enqueue_receipts
            try:
                record = next(row for row in self.records if row['id']==id)
                self.registration = enqueue_receipts(self.host, [record])
                if self.registration is None:
                    self.status.setText('本次尚未登记同步，请等待工作台恢复。')
                    return
                self.status.setText('已申请后台同步。可关闭本窗口，从后台作业中心查看原任务。')
                self.update_buttons()
            except (ValueError, StopIteration) as exc:
                self.status.setText('排队待处理 · '+str(exc))
            return
        def started(r):
            self.render((r, None))
            if r['state'] == 'READY' and not self.payment_review:
                self.pending_save = True
        def operation(_):
            from aoxiang_receipt_scope import require
            require(self.host.work_repository.path,[{'key':id,'basis':self.current['basis']}])
            return self.client.request('receipt.start', purchase_id=id)
        self.run(operation, started)

    def retry_save(self):
        if self.payment_review and not self.posted_receipt:
            approval = self.review_amount()
            if approval:
                self.save_receipt(approval)
            return
        self.pending_save = True
        self.on_idle()

    def review_amount(self):
        if not self.current or self.current['state'] != 'READY':
            return None
        change, record = self.payment_review, self.current
        stamp = review_stamp(change,record['id'],record['scope']['orderId'],record['manifest']['sha256'])
        dialog = QDialog(self)
        dialog.setWindowTitle('核对原采购实收')
        dialog.resize(760,430)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('采购单 '+stamp['order_id']+' · '+self.basis_note.text()))
        layout.addWidget(label('按原采购实收入账。付款差额请按实际凭据说明。','muted'))
        table, model = grid(dialog,['SKU','付款数量','原款（元）','现款（元）','差额（元）'])
        model.replace(change['rows'])
        from joined_filter_ui import business_grid
        business_grid('orders.ax.receipt_check',dialog,layout,table)
        layout.addWidget(table,1)
        form = QFormLayout()
        reviewer, basis = QLineEdit(), QLineEdit()
        form.addRow('核对人',reviewer)
        form.addRow('差额处理依据',basis)
        layout.addLayout(form)
        row = QHBoxLayout()
        accept = button('确认并保存实收',dialog.accept,True)
        def enabled():
            accept.setEnabled(bool(reviewer.text().strip() and basis.text().strip()))
        reviewer.textChanged.connect(enabled)
        basis.textChanged.connect(enabled)
        enabled()
        row.addWidget(accept)
        row.addWidget(button('返回',dialog.reject))
        layout.addLayout(row)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return {'stamp':stamp,'reviewer':reviewer.text(),'basis':basis.text()}
        finally:
            dialog.deleteLater()
        return None

    def save_receipt(self, approval=None):
        id, manifest = self.current['id'], self.current['manifest']
        self.local_cancel = threading.Event()
        self.local_saving = True
        def operation(progress):
            record, observation, state = self.status_data(id)
            if record['state']=='SYNCED':
                return record,observation,state
            if record['state']!='READY' or record['manifest']['sha256']!=manifest['sha256']:
                raise ValueError('收货原件或原采购状态已变化，请重新打开核对')
            context = self.folder / 'purchase-packages' / id / '本地任务索引.json'
            receipt = state['posted_receipt']
            if not receipt:
                if state['correction_block']:
                    raise ValueError(state['correction_block'])
                if not context.is_file():
                    raise ValueError('原采购付款依据未找到；保留终态及原件，不能猜测写入实收')
                package = json.loads(context.read_text(encoding='utf-8'))
                config = self.client.request('configuration')
                from aoxiang_receipts import require_saved_reader
                require_saved_reader(self.client,record,config)
                receipt = synchronize(self.host.work_repository.path, package, manifest, config, Directory(self.folder).suppliers(), record=record,
                                      approval=approval, cancel=self.local_cancel, progress=progress)
            from runtime_support import checkpoint
            checkpoint(self.local_cancel)
            progress('正式实收已保存，登记同步回执；若回执中断，重试不会新增实收版本。')
            reply = self.client.request('receipt.synced', purchase_id=id, manifest_sha256=manifest['sha256'], receipt=receipt)
            verify_acknowledgement(reply,record,receipt)
            return self.status_data(id,acknowledged=(record,receipt))
        def saved(data):
            self.local_saving = False
            self.render(data)
        self.run(operation, saved)

    def stop(self):
        if self.local_saving:
            self.local_cancel.set()
            self.status.setText('已请求停止。若已进入最终提交，等待提交结束；不强杀、不撤销已保存实收。')
            self.update_buttons()
        elif self.current:
            id = self.current['id']
            self.run(lambda _: self.client.request('receipt.pause', purchase_id=id), lambda r: self.render((r, None)))

    def failure(self, text):
        self.local_saving = self.pending_save = False
        self.poll.stop()
        if self.current:
            self.current = {**self.current, 'active': False}
        super().failure(text)


def open_receipts(parent, host, head, *, focus=None):
    if focus is None:
        binding = (head.get('platform_tracking') or {}).get('receipt_binding')
        if binding:
            focus = binding['purchase_id']
    if center := getattr(host, 'production_tasks', None):
        key = ('ax-receipt', head['oid'], head['warehouse'], head['revision'], focus)
        return center.show_view(key, lambda: ReceiptDialog(host, host, head, focus=focus, queued=True))
    return show_modal(host, ReceiptDialog(parent, host, head, focus=focus))
