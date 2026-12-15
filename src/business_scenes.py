"""Top-level business navigation and home task shortcuts."""
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QTabWidget
from ui_controls import button, label


def tracking_page(host):
    from fulfillment_desk import FulfillmentDesk
    from order_analytics_ui import AnalyticsWidget
    from inventory_structure_ui import InventoryWidget

    orders = QWidget()
    v = QVBoxLayout(orders)
    v.setContentsMargins(11, 6, 11, 5)
    host.tracking_tabs = QTabWidget(orders)
    host.tracking_tabs.setObjectName('fulfillmentTabs')
    host.tracking_tabs.tabBar().setObjectName('fulfillmentContextTabs')
    host.tracking_tabs.tabBar().setDrawBase(False)
    from PySide6.QtCore import Qt
    heading = label('订单履约工作台', 'fulfillmentHeading')
    heading.setWordWrap(False)
    host.tracking_tabs.setCornerWidget(heading, Qt.Corner.TopLeftCorner)
    host.fulfillment = FulfillmentDesk(host, host.tracking_tabs)
    host.followup = host.fulfillment.pages[None]
    host.analytics = AnalyticsWidget(host)
    host.tracking_tabs.addTab(host.fulfillment,'流程处理')
    host.tracking_tabs.addTab(host.analytics,'经营分析')
    host.inventory = InventoryWidget(host)
    host.tracking_tabs.addTab(host.inventory,'货盘结构')
    v.addWidget(host.tracking_tabs, 1)
    host.tracking_tabs.currentChanged.connect(lambda _: host.fulfillment.entered() if orders.isVisible() else None)
    return orders


def install(host, nav):
    """Keep established section IDs so historical and smoke callers stay valid."""
    host.sections.addWidget(tracking_page(host))  # 3
    from parameter_scene import ParameterScene
    host.parameter_scene = ParameterScene(host)
    host.sections.addWidget(host.parameter_scene)  # 4
    host.top_nav[1].setText('补货出单')
    host.top_nav[2].setText('决策复查')
    tracking = button('订单跟踪', lambda: open_tracking(host))
    from configuration_home import maintenance_tools, open_view
    host.configuration_scenes = {}
    settings = button('补货策略中心', lambda: open_view(host, 'parameters'))
    nav.addWidget(button('商品目录', lambda: open_view(host, 'product-catalog')))
    nav.addWidget(button('商品准入管理', lambda: open_view(host, 'admission')))
    nav.addWidget(button('补货计划库', lambda: open_view(host, 'plans')))
    nav.addWidget(button('配置高级维护', lambda: maintenance_tools(host)))
    nav.insertWidget(2, tracking)
    nav.insertWidget(4, settings)
    host.top_nav.extend([tracking, settings])
    from store_profile_ui import open_page as open_store_profiles
    profiles = button('门店档案', lambda: open_store_profiles(host))
    nav.insertWidget(nav.indexOf(settings)+1, profiles)
    from material_ui import open_desk
    host.material_entry = button('物料单',lambda:open_desk(host))
    nav.insertWidget(nav.indexOf(tracking),host.material_entry)
    from special_ui import open_desk as open_special
    for kind,title in (('policy','政策订单'),('opening','新店开业')):
        nav.insertWidget(nav.indexOf(tracking),button(title,lambda checked=False,k=kind:open_special(host,k)))
    from special_schedule import install as install_special_schedule
    install_special_schedule(host)

    from order_analytics_ui import open_analytics
    nav.addWidget(button('经营分析与报表', lambda: open_analytics(host)))
    host.nav[3].setText('④ 核对与签发')
    host.issue_btn.setText('确认签发')
    host.merchant_btn.setText('确认签发并导出')
    host.overview_page.layout().addWidget(SigningFooter(host))
    from business_flow_ui import install_review
    install_review(host)


def open_tracking(host, number='', pending=False, *, all_warehouses=False):
    from PySide6.QtCore import QSignalBlocker
    widget = host.followup
    desk = getattr(host, 'fulfillment', None)
    if desk is not None and (number or pending):
        desk.overview()
        widget.fixed_scope = None
        widget.checked.clear()
        widget.layout_bridge.choose_group('unfinished' if pending else 'all')
    if hasattr(host,'tracking_tabs'):host.tracking_tabs.setCurrentIndex(0)
    if number or pending:
        widget.start.clear()
        widget.end.clear()
        widget.search.setText(number)
        if all_warehouses:
            warehouse = QSignalBlocker(widget.warehouse_filter)
            kind = QSignalBlocker(widget.order_kind)
            widget.warehouse_filter.setCurrentIndex(0)
            widget.order_kind.setCurrentIndex(widget.order_kind.findData('normal_model'))
            del warehouse, kind
        blocker = QSignalBlocker(widget.status)
        widget.status.setCurrentIndex(1 if pending else 0)
        del blocker
    host.show_section(3)
    if number or pending:widget.query()


class SigningFooter(QWidget):
    def __init__(self, host):
        super().__init__(host.overview_page)
        self.host = host
        self.receipt = self._scope = None
        self.setObjectName('signingExportFooter')
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.summary = label('签发导出 · 0 / 0 份 · 成功 0 · 失败 0 · 山东 0 / 0 · 河北 0 / 0', 'muted')
        self.summary.setWordWrap(False)
        row.addWidget(self.summary, 1)
        self.results = button('查看导出结果', self.show_result)
        self.folder = button('打开导出目录', self.open_folder)
        self.followup = button('查看本轮回传进度', self.open_followup)
        self.import_returns = button('直接导入本轮回传', self.import_signed_returns, True)
        self.import_returns.setToolTip('只核对本次签发成功的仓单，可一次选择多家门店的回传文件。')
        self.import_returns.hide()
        self.followup.setVisible(False)
        row.addWidget(self.results)
        row.addWidget(self.folder)
        self.setFixedHeight(max(self.results.sizeHint().height(), self.folder.sizeHint().height()) + 4)
        self.results.setEnabled(False)
        self.folder.setEnabled(False)
        host.signing_footer = self

    def clear(self):
        self.receipt = self._scope = None
        self.summary.setText('本轮尚无签发导出回执')
        self.results.setEnabled(False)
        self.folder.setEnabled(False)
        for widget in (self.import_returns, self.followup):
            widget.setEnabled(False)
            widget.hide()
        review = getattr(getattr(self.host, 'daily_desk', None), 'review', None)
        if review:
            review.receipt_note.update_text('')
            review.receipt_note.hide()

    def scope(self, receipt):
        from daily_signing_state import key
        from scheduled_snapshots import identity_for
        h = self.host
        if not receipt or not receipt.get('files') or receipt.get('kind') != 'merchant':
            return None
        files = []
        for item in receipt['files']:
            day, store, wh = (item.get(k) for k in ('day', 'store', 'warehouse'))
            head = item.get('head') or {}
            if (not store or not wh or day != h.job_day or store not in h.results or
                    head and (head.get('day'), head.get('store'), head.get('warehouse')) != (day, store, wh)):
                return None
            files.append((store, wh, id(identity_for(h.results, store)), key(head)))
        return (id(h.production), id(h.loaded), getattr(h, 'scheduled_source_run', None), h.job_day, receipt.get('id'), tuple(files))

    def update_receipt(self, receipt):
        self._scope = self.scope(receipt)
        if self._scope is None:
            self.clear()
            return
        self.receipt = receipt
        self.summary.setText(signing_export_summary(receipt))
        self.results.setEnabled(True)
        self.folder.setEnabled(True)
        self.sync()

    def sync(self):
        if not self.receipt:
            return
        if self._scope != self.scope(self.receipt):
            self.clear()
            return
        from daily_signing_state import writable
        visible = writable(self.host) and bool(self.successful_heads())
        for widget in (self.import_returns, self.followup):
            widget.setVisible(visible)
            widget.setEnabled(visible and not self.host.worker)

    def successful_heads(self):
        from export_receipts import finished_file
        if not self.receipt or self.receipt.get('pending_signature'):
            return []
        return [f['head'] for f in self.receipt['files'] if f.get('head') and finished_file(f)]

    def current_heads(self):
        import sqlite3
        from daily_signing_state import writable, require_current
        if not writable(self.host) or self.host.worker or not self.refresh_receipt():
            return []
        heads = self.successful_heads()
        if heads:
            try:
                require_current(self.host.work_repository.path, heads)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.host.status.setText('无法核实原签发仓单，已停止本轮回传。' + str(exc))
                return []
        return heads

    def open_followup(self):
        heads = self.current_heads()
        if heads:
            self.host.fulfillment.open_handoff('return', heads)

    def import_signed_returns(self):
        from PySide6.QtWidgets import QFileDialog
        from lifecycle_batch_ui import import_batch
        heads = self.current_heads()
        if not heads:
            return
        scope = self._scope
        paths, _ = QFileDialog.getOpenFileNames(self.host, '选择本轮门店回传文件', '', 'Excel (*.xlsx)')
        if not paths:
            return
        from work_feedback_ui import checking
        checking(self.host,f'门店回传 · 正在识别 {len(paths)} 份文件 · 原范围 {len(heads)} 张仓单')
        if self._scope != scope or self.current_heads() != heads:
            self.host.status.setText('选择文件期间，可办理的签发批次或仓单已变化。未导入，请核对本轮回传范围。')
            return
        desk = self.host.fulfillment
        # Keep an order-level view throughout the batch. The separate return
        # tab is still available for historic files, corrections and exports.
        desk.open_handoff(None, heads, signed_batch=True)
        page = desk.current
        import_batch(page, self.host, 'return', scope=heads, paths=paths, guided=True, on_saved=page.imported)

    def refresh_receipt(self):
        from export_recovery import load
        self.sync()
        if self.receipt and self.receipt.get('id'):
            try:
                receipt = load(self.host.work_repository.path, self.receipt['id'])
                if self.scope(receipt) != self._scope:
                    raise ValueError('本次签发的仓单范围或版本已变更')
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                self.clear()
                self.host.status.setText('本轮导出回执无法核实，请在订单跟踪核对原单。' + str(exc))
                return None
            self.update_receipt(receipt)
        return self.receipt

    def show_result(self):
        receipt = self.refresh_receipt()
        if receipt:
            issue_result(self.host, receipt)

    def open_folder(self):
        from pathlib import Path
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        receipt = self.refresh_receipt()
        if not receipt:
            return
        files = receipt['files']
        path = next((f['recovered']['path'] for f in files if f.get('recovered', {}).get('path')), None)
        if not path:
            path = next((f['path'] for f in files if f.get('path')), None)
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))


def signing_export_summary(receipt):
    from export_receipts import progress_summary
    return progress_summary(receipt)


def issue_result(host, receipt):
    """The original receipt retains every affected file and signing identity."""
    from PySide6.QtWidgets import QDialog, QPlainTextEdit
    from table_readability import fit_window
    from business_ui import grid
    from export_receipts import finished_file
    dialog = QDialog(host)
    dialog.setWindowTitle('签发与导出结果')
    fit_window(dialog, 1120, 645)
    layout = QVBoxLayout(dialog)
    heading = label('', 'section')
    layout.addWidget(heading)
    table, model = grid(dialog, ['仓', '完整补货单号', '修订', '文件状态', '保存路径', '原因或阶段'])
    for col, width in enumerate((90, 275, 65, 105, 345, 380)):
        table.setColumnWidth(col, width)
    layout.addWidget(table, 1)
    notes = ''
    detail = QPlainTextEdit()
    detail.setReadOnly(True)
    detail.setFixedHeight(92)
    layout.addWidget(detail)
    def picked(index):
        data = model.rows[index.row()]
        detail.setPlainText('\n'.join([data[1], data[4], data[5], notes]).strip())
    table.clicked.connect(picked)
    row = QHBoxLayout()
    row.addWidget(button('打开导出目录', host.signing_footer.open_folder))
    def refresh(current):
        nonlocal notes
        reason = (current.get('failure') or {}).get('reason', '')
        rows = []
        for file in current.get('files', []):
            head = file.get('head') or {}
            revision = head.get('revision')
            recovered = (file.get('recovered') or {}).get('path')
            error = file.get('error') or (reason if not finished_file(file) else '')
            if recovered and file.get('error'):
                error += '\n原路径 ' + file['path']
            rows.append([file['warehouse'], head.get('number', '原签发身份待核'),
                         f'V{revision:03d}' if revision else '', file['state'],
                         recovered or file['path'], error or file.get('stage', '')])
        model.replace(rows)
        heading.setText(signing_export_summary(current))
        notes = '\n'.join(dict.fromkeys([current.get('signature', ''), *current.get('warnings', [])])).strip()
        detail.setPlainText(notes)
        retry_button.setVisible(bool(current.get('id') and any(not finished_file(f) for f in current.get('files', []))))

    def retry():
        import export_recovery_ui
        original = host.signing_footer.refresh_receipt()
        if not original or original.get('id') != receipt['id']:
            return
        export_recovery_ui.show(dialog, host.work_repository.path, task_id=receipt['id'])
        current = host.signing_footer.refresh_receipt()
        if current and current.get('id') == receipt['id']:
            refresh(current)
    retry_button = button('按原签发记录重试', retry)
    row.addWidget(retry_button)
    refresh(receipt)
    def current_orders():
        dialog.accept()
        if hasattr(host, 'job_day'):
            host.followup.start.setText(host.job_day)
            host.followup.end.setText(host.job_day)
        host.followup.search.clear()
        host.followup.checked.clear()
        host.tracking_stale = True
        from PySide6.QtCore import QSignalBlocker
        with QSignalBlocker(host.followup.status):
            host.followup.status.setCurrentIndex(0)
        open_tracking(host)
    row.addWidget(button('查看当日订单跟踪', current_orders))
    row.addWidget(button('继续本次补货', dialog.accept))
    layout.addLayout(row)
    dialog.exec()
