"""Bounded, read-only order lists. Only the explicit action can accept a batch."""
from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QLabel, QLayout, QPlainTextEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)


class BatchConfirmation(QDialog):
    def __init__(self, parent, title, summary, headers, rows, widths, note, action, *, enabled=True):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setObjectName('axBatchConfirmation')
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.summary = QLabel(summary)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setObjectName('section')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = table = QTableWidget(len(rows), len(headers))
        table.setObjectName('axConfirmRows')
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setTabKeyNavigation(False)
        table.setWordWrap(False)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumSize(0, 0)
        table.verticalHeader().setDefaultSectionSize(max(34, table.fontMetrics().height()+14))
        table.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate(widths):
            table.setColumnWidth(col, width)
        for n, row in enumerate(rows):
            for col, value in enumerate(row):
                cell = QTableWidgetItem(str(value or '—'))
                cell.setToolTip(cell.text())
                table.setItem(n, col, cell)
        layout.addWidget(table, 1)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setTabChangesFocus(True)
        self.detail.setAccessibleName('当前仓单完整信息')
        self.detail.setPlaceholderText('点行查看完整信息，不改变办理范围。')
        layout.addWidget(self.detail)

        def display(n):
            if n < 0:
                self.detail.clear()
                return
            self.detail.setPlainText('　·　'.join(f'{h} {v}' for h, v in zip(headers, rows[n]) if v))

        table.currentCellChanged.connect(lambda row, *_: display(row))
        if rows:
            table.setCurrentCell(0, 0)
        self.note = QLabel(note)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        commands = QHBoxLayout()
        commands.addStretch()
        self.cancel_btn = QPushButton('取消' if enabled else '返回原批次')
        self.cancel_btn.clicked.connect(self.reject)
        self.cancel_btn.setDefault(True)
        commands.addWidget(self.cancel_btn)
        self.action_btn = QPushButton(action)
        self.action_btn.setObjectName('primary')
        self.action_btn.setEnabled(enabled)
        self.action_btn.setAutoDefault(False)
        self.action_btn.clicked.connect(self.accept)
        commands.addWidget(self.action_btn)
        layout.addLayout(commands)
        self._fit(parent.screen() if parent else self.screen())

    def _fit(self, screen):
        if not screen:
            return
        area = screen.availableGeometry()
        # Leave room for the Windows title bar and resize borders, also at high DPI.
        width = min(1280, max(1, area.width()-36))
        height = max(1, area.height()*4//5-56)
        self.setMaximumSize(max(1, area.width()-36), height)
        self.setMinimumSize(min(width, 640), min(height, 340))
        self.layout().setSpacing(4 if height < 360 else 8)
        self.detail.setFixedHeight(min(max(40, height//6), self.detail.fontMetrics().lineSpacing()*3+14))
        self.resize(width, min(height, 340 + min(self.table.rowCount(), 10)*34))
        bounds = self.frameGeometry()
        bounds.moveCenter(area.center())
        self.move(bounds.topLeft())

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, '_connected', False) and self.windowHandle():
            self.windowHandle().screenChanged.connect(self._fit)
            self._connected = True

    def accept(self):
        if self.action_btn.isEnabled():
            super().accept()


def _identity(item):
    head = item.get('head') or item.get('basis') or {}
    return (item.get('display_name') or head.get('name') or head.get('store'),
            head.get('warehouse'), head.get('number') or item['key'])


def confirm_items(parent, title, items, note, action):
    rows = [(*_identity(i), i.get('order_id') or ((i.get('result') or {}).get('binding') or {}).get('orderId')
             or (i.get('purchase_observation') or {}).get('taskId') or '—') for i in items]
    dialog = BatchConfirmation(parent, title, f'本次勾选 {len(items)} 张',
                               ['门店', '仓', '补货单号', '原采购单或任务号'], rows,
                               [260, 100, 345, 260], note, f'{action} {len(items)} 张')
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def confirm_rebuild(parent, reviews):
    total = len(reviews)
    allowed = sum(r.eligible for r in reviews)
    held = Counter(r.decision for r in reviews if not r.eligible)
    summary = f'已选 {total} 张　可更新 {allowed} 张　保留 {total-allowed} 张'
    if held:
        summary += '（'+'、'.join(f'{key} {n}' for key,n in held.items())+'）'
    rows = []
    for r in reviews:
        name, warehouse, number = _identity(r.item)
        reason = r.reason.removeprefix(str(number)+'：')
        rows.append((name, warehouse, r.decision, reason, number, r.order or '未关联', r.task or '未取得'))
    dialog = BatchConfirmation(
        parent, '核对原采购并更新预览', summary,
        ['门店', '仓', '本次处理', '依据与下一步', '补货单号', '原采购单号', '原受理任务号'],
        rows, [162, 70, 110, 293, 258, 163, 152],
        '仅已证明未上传或已核实作废且无实收待办的仓单可更新。结果未明请继续核对原采购。'
        '本次不上传，新预览需另行确认上传。',
        f'更新可处理的 {allowed} 张', enabled=allowed > 0)
    for n,r in enumerate(reviews):
        status = dialog.table.item(n,2)
        font = status.font()
        font.setBold(r.eligible)
        status.setFont(font)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
