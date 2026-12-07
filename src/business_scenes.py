"""Top-level business navigation and home task shortcuts."""
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QTabWidget
from ui_controls import button, label


def clear_layout(layout, keep=()):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            widget = item.widget()
            if widget not in keep:
                widget.hide()
                widget.deleteLater()
        elif item.layout():
            clear_layout(item.layout(), keep)
            item.layout().deleteLater()


def tracking_page(host):
    from lifecycle_home_ui import LifecycleWidget
    from order_analytics_ui import AnalyticsWidget
    from inventory_structure_ui import InventoryWidget

    orders = QWidget()
    v = QVBoxLayout(orders)
    v.addWidget(label('订单跟踪', 'title'))
    v.addWidget(label('总览看各单进度；进入回传处理、聚水潭出单、付款核对或收货核对，完成当前动作。', 'muted'))
    host.tracking_tabs = QTabWidget(orders)
    host.followup = LifecycleWidget(host, parent=host.tracking_tabs)
    host.analytics = AnalyticsWidget(host)
    host.tracking_tabs.addTab(host.followup,'流程处理')
    host.tracking_tabs.addTab(host.analytics,'经营分析')
    host.inventory = InventoryWidget(host)
    host.tracking_tabs.addTab(host.inventory,'货盘结构')
    v.addWidget(host.tracking_tabs, 1)
    return orders


def install(host, home_layout, nav):
    """Keep established section IDs so historical and smoke callers stay valid."""
    host.sections.addWidget(tracking_page(host))  # 3
    from parameter_scene import ParameterScene
    host.parameter_scene = ParameterScene(host)
    host.sections.addWidget(host.parameter_scene)  # 4
    host.top_nav[1].setText('补货出单')
    host.top_nav[2].setText('决策复查')
    tracking = button('订单跟踪', lambda: host.show_section(3))
    settings = button('参数设置', lambda: host.show_section(4))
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

    clear_layout(home_layout, (host.home_status, host.recent))
    home_layout.addWidget(label('今天要完成什么？', 'title'))
    home_layout.addWidget(host.home_status)
    from business_flow_ui import HomeTasks
    host.home_tasks = HomeTasks(host)
    home_layout.addWidget(host.home_tasks)
    row = QHBoxLayout()
    row.addWidget(button('继续已保存的今日草稿', host.resume_today))
    row.addWidget(button('全部未收齐订单', lambda: open_tracking(host, pending=True)))
    from order_analytics_ui import open_analytics
    row.addWidget(button('经营分析与报表', lambda: open_analytics(host)))
    row.addStretch()
    row.addWidget(button('数据维护', host.storage_copy))
    home_layout.addLayout(row)
    home_layout.addWidget(label('签发、门店回传、门店付款、门店实际收货分别保存；原签发和当时依据可随时复查。使用指南：F1。', 'muted'))
    host.nav[3].setText('④ 核对与签发')
    host.issue_btn.setText('确认签发')
    host.merchant_btn.setText('确认签发并导出')
    host.overview_page.layout().addWidget(SigningFooter(host))
    from business_flow_ui import install_review
    install_review(host)


def open_tracking(host, number='', pending=False):
    from PySide6.QtCore import QSignalBlocker
    widget = host.followup
    if hasattr(host,'tracking_tabs'):host.tracking_tabs.setCurrentIndex(0)
    if number or pending:
        widget.start.clear()
        widget.end.clear()
        widget.search.setText(number)
        blocker = QSignalBlocker(widget.status)
        widget.status.setCurrentIndex(1 if pending else 0)
        del blocker
    host.show_section(3)
    if number or pending:widget.query()


class SigningFooter(QWidget):
    def __init__(self, host):
        super().__init__(host.overview_page)
        self.host = host
        self.receipt = None
        self.setObjectName('signingExportFooter')
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.summary = label('签发导出 · 0 / 0 份 · 成功 0 · 失败 0 · 山东 0 / 0 · 河北 0 / 0', 'muted')
        self.summary.setWordWrap(False)
        row.addWidget(self.summary, 1)
        self.results = button('查看导出结果', self.show_result)
        self.folder = button('打开导出目录', self.open_folder)
        row.addWidget(self.results)
        row.addWidget(self.folder)
        self.setFixedHeight(max(self.results.sizeHint().height(), self.folder.sizeHint().height()) + 4)
        self.results.setEnabled(False)
        self.folder.setEnabled(False)
        host.signing_footer = self

    def update_receipt(self, receipt):
        self.receipt = receipt
        self.summary.setText(signing_export_summary(receipt))
        self.results.setEnabled(True)
        self.folder.setEnabled(bool(receipt.get('files')))

    def refresh_receipt(self):
        from export_recovery import load
        if self.receipt and self.receipt.get('id'):
            try:
                receipt = load(self.host.work_repository.path, self.receipt['id'])
            except (OSError, ValueError):
                return self.receipt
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
        files = self.receipt['files']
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
        export_recovery_ui.show(dialog, host.work_repository.path, task_id=receipt['id'])
        refresh(host.signing_footer.refresh_receipt() or receipt)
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
