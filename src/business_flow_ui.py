"""Focused navigation and presentation, sharing all existing business actions."""
from PySide6.QtCore import Qt, QSignalBlocker, QTimer, QObject, QEvent, Signal
from PySide6.QtWidgets import (QWidget, QFrame, QVBoxLayout, QHBoxLayout, QProgressBar,
    QToolButton, QTableView, QAbstractItemView, QComboBox, QDialog, QPushButton, QSizePolicy)
from ui_controls import label, button
from history_tasks import HistoryReader
import business_flow
from console_layout import ResponsiveGrid
from home_console_data import clock


def disclosure(title, parent=None):
    toggle = QToolButton(parent)
    toggle.setText(title)
    toggle.setCheckable(True)
    toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    toggle.setArrowType(Qt.ArrowType.RightArrow)
    body = QWidget(parent)
    layout = QVBoxLayout(body)
    layout.setContentsMargins(0, 0, 0, 0)
    body.hide()
    def changed(checked):
        body.setVisible(checked)
        toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
    toggle.toggled.connect(changed)
    return toggle, body, layout


class TaskCard(QPushButton):
    def sizeHint(self):
        return self.layout().sizeHint() if self.layout() else super().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize() if self.layout() else super().minimumSizeHint()


class HomeTasks(QFrame):
    changed = Signal()
    TITLES = {'return': '待门店回传', 'operations': '待运营签发', 'payment': '付款／采购待办',
              'receipt': '待收货核对', 'attention': '需重新核对'}

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.data = self.updated = None
        self.busy = False
        self.stale = True
        self.busy_retries = 0
        self.reader = HistoryReader(host.work_repository.path, host.repository.folder / 'lifecycle_index.sqlite3', self)
        self.setObjectName('consolePanel')
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(7)
        header = QHBoxLayout()
        header.addWidget(label('订单执行待办', 'consoleHeading'), 1)
        self.refresh_btn = button('刷新待办', self.refresh)
        self.stop_btn = button('停止查询', self.stop)
        header.addWidget(self.refresh_btn)
        header.addWidget(self.stop_btn)
        v.addLayout(header)
        self.buttons, self.counts, self.scopes = {}, {}, {}
        for key, title in self.TITLES.items():
            b = TaskCard()
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            b.setAutoDefault(False)
            b.clicked.connect(lambda checked=False, k=key: self.open_group(k))
            b.setObjectName('consoleTaskCard')
            b.setProperty('attention', key == 'attention')
            b.setAccessibleName(title)
            b.setEnabled(False)
            box = QVBoxLayout(b)
            box.setContentsMargins(10, 6, 10, 7)
            box.setSpacing(2)
            for widget in (label(title, 'consoleCardCaption'), label('—', 'consoleNumber'), label('待读取', 'consoleNote')):
                widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                box.addWidget(widget)
            self.buttons[key] = b
            self.counts[key] = box.itemAt(1).widget()
            self.scopes[key] = box.itemAt(2).widget()
        self.cards = ResponsiveGrid(list(self.buttons.values()), 5, 142)
        v.addWidget(self.cards)
        self.note = label('正在准备待办查询…', 'consoleNote')
        v.addWidget(self.note)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        v.addWidget(self.progress)
        self.unfinished_btn = button('全部未完成订单', self.open_unfinished)
        from business_scenes import open_tracking
        self.receipt_btn = button('全部未收齐订单', lambda: open_tracking(host, pending=True, all_warehouses=True))
        self.batch_btn = button('查看最近未完成分配批次', self.open_batch)
        self.unfinished_btn.setEnabled(False)
        self.batch_btn.setEnabled(False)
        v.addWidget(ResponsiveGrid([self.unfinished_btn, self.receipt_btn, self.batch_btn], 3, 190))
        self.production_captions = {'allocation': '待库存分配', 'platform': '待平台处理', 'purchase': '待翱象采购'}
        self.production_buttons = {key: button(caption, lambda checked=False, k=key: self.open_production(k))
                                   for key, caption in self.production_captions.items()}
        self.production_entries = ResponsiveGrid(list(self.production_buttons.values()), 3, 190)
        self.production_entries.hide()
        v.addWidget(self.production_entries)
        self.stop_btn.hide()

    def refresh_if_due(self):
        if self.stale or not self.updated or (clock() - self.updated).total_seconds() >= 60:
            self.refresh()

    def invalidate(self):
        self.stale = True
        self.busy_retries = 0
        if not self.busy:
            QTimer.singleShot(0, self, self.refresh_if_due)

    def refresh(self):
        if self.host.closing or self.busy:
            return
        self.busy = True
        self.stale = False
        self.refresh_btn.setEnabled(False)
        self.stop_btn.show()
        self.progress.setRange(0, 0)
        self.progress.show()
        self.note.setText('正在读取单据状态，可继续使用其他页面。')
        self.changed.emit()
        self.reader.request({'kind': 'business_home'}, self.ready, self.failed, self.progressed)

    def progressed(self, p):
        self.progress.setRange(0, max(1, p['total']))
        self.progress.setValue(p['done'])
        self.note.setText(f"正在读取签发 {p['done']} / {p['total']}。")

    def finish(self):
        self.busy = False
        self.progress.hide()
        self.stop_btn.hide()
        self.refresh_btn.setEnabled(True)

    def ready(self, data):
        self.finish()
        self.busy_retries = 0
        self.note.setToolTip('')
        self.data, self.updated = data, clock()
        for key, b in self.buttons.items():
            rows = data['groups'][key]
            count = len(rows)
            stores = len({r['store'] for r in rows})
            scope = f'{stores:,} 家门店'
            if rows:
                scope += f" · 最早签发 {max(r.get('wait_days', 0) for r in rows)} 天"
            self.counts[key].setText(f'{count:,}')
            self.scopes[key].setText(scope)
            b.setAccessibleName(f'{self.TITLES[key]} {count:,} 张仓单')
            b.setToolTip(f'{self.TITLES[key]} · {count:,} 张仓单 · {scope}。等待天数按原签发日计。')
            b.setEnabled(bool(count))
        counts = data.get('production', {})
        for key, control in self.production_buttons.items():
            total = len(counts.get(key, ()))
            control.setText(f'{self.production_captions[key]} {total} 张')
            control.setEnabled(bool(total))
        self.production_entries.setVisible(any(counts.values()))
        batch = data['latest_batch']
        self.unfinished_btn.setEnabled(bool(data['unfinished']))
        self.batch_btn.setEnabled(batch is not None)
        self.batch_btn.setToolTip(batch.get('label', '') if batch else '暂无未完成分配批次')
        self.note.setText(f"不限业务日期 · 共查 {data['total']:,} 张仓单 · 需重新核对与其他待办可能重叠")
        self.changed.emit()
        if self.stale and not self.host.closing:
            QTimer.singleShot(0, self.refresh)

    def stop(self):
        self.reader.cancel()
        self.finish()
        self.stale = True
        self.note.setText('已停止本次读取，可刷新重试。')
        self.changed.emit()

    def failed(self, text):
        self.finish()
        self.note.setToolTip(text)
        if not self.host.closing and (self.stale or
                self.busy_retries < 2 and ('locked' in text.lower() or '在查询期间变化' in text)):
            self.busy_retries += 1
            self.note.setText('仓单正在更新，稍后自动刷新原范围。')
            QTimer.singleShot(400*self.busy_retries, self, self.refresh)
            return
        self.note.setText('待办读取失败 · ' + ('仍显示上次有效结果，可刷新重试。' if self.data else '可刷新重试。'))
        self.changed.emit()

    def open_orders(self, title, heads):
        desk = getattr(self.host, 'fulfillment', None)
        if desk is not None:
            desk.open_home(None, heads)
            return
        from lifecycle_home_ui import LifecycleWidget

        d = QDialog(self.host)
        d.setWindowTitle(title)
        d.resize(1360, 850)
        layout = QVBoxLayout(d)
        panel = LifecycleWidget(self.host, scope=heads)
        panel.start.clear()
        panel.end.clear()
        layout.addWidget(panel)
        layout.addWidget(button('关闭', d.reject))
        QTimer.singleShot(0, panel.query)
        try:
            d.exec()
        finally:
            panel.shutdown()
            d.deleteLater()

    def open_unfinished(self):
        if self.data and self.data['unfinished']:
            self.open_orders('全部未完成 · 限定首页所列仓单', self.data['unfinished'])
            self.refresh()

    def open_production(self, key):
        heads = (self.data or {}).get('production', {}).get(key, ())
        if heads:
            self.host.fulfillment.open_handoff('payment' if key == 'purchase' else 'jst', heads)

    def open_group(self, key):
        if not self.data or not self.data['groups'][key]:
            return
        heads = self.data['groups'][key]
        desk = getattr(self.host, 'fulfillment', None)
        if desk is not None:
            stage = key
            if key == 'attention':
                stage = 'payment' if all(h.get('purchase_history') and h.get('next') == 'payment'
                                         for h in heads) else None
            desk.open_handoff(stage, heads)
            return
        if key == 'attention':
            self.open_orders('需重新核对 · 限定首页所列仓单', heads)
        else:
            from lifecycle_home_ui import StageDialog

            d = StageDialog(self.host.followup, key, heads, inherit_filters=False)
            try:
                d.exec()
            finally:
                d.deleteLater()
        self.refresh()

    def open_batch(self):
        if not self.data or not self.data['latest_batch']:
            return
        desk = getattr(self.host, 'fulfillment', None)
        if desk is not None:
            desk.open_home('jst', batch_id=self.data['latest_batch']['batch_id'])
            return
        from lifecycle_home_ui import StageDialog

        d = StageDialog(self.host.followup, 'jst', inherit_filters=False)
        d.panel.batch_id = self.data['latest_batch']['batch_id']
        d.panel.scope = None
        previous = getattr(self.host, '_large_io_dialog', None)
        self.host._large_io_dialog = d
        try:
            d.exec()
        finally:
            self.host._large_io_dialog = previous
            d.deleteLater()
        self.refresh()


class FixedColumns(QObject):
    """Overlay shares the original model/selection; no row copies or reordering."""
    def __init__(self, table, columns=(0, 1)):
        super().__init__(table)
        self.table = table
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.sync)
        view = self.view = QTableView(table)
        view.setModel(table.model())
        view.setSelectionModel(table.selectionModel())
        view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        view.setSelectionBehavior(table.selectionBehavior())
        view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollMode(table.verticalScrollMode())
        view.verticalHeader().hide()
        view.setAlternatingRowColors(True)
        view.clicked.connect(lambda i: table.cellClicked.emit(i.row(), i.column()))
        table.verticalScrollBar().valueChanged.connect(view.verticalScrollBar().setValue)
        view.verticalScrollBar().valueChanged.connect(table.verticalScrollBar().setValue)
        table.horizontalHeader().sectionResized.connect(lambda *_: self.sync())
        table.verticalHeader().sectionResized.connect(lambda *_: self.sync())
        table.model().rowsInserted.connect(lambda *_: self.timer.start(0))
        table.model().modelReset.connect(lambda *_: self.timer.start(0))
        self.set_columns(columns)
        table.installEventFilter(self)

    def set_columns(self, columns):
        self.columns = columns
        header = self.view.horizontalHeader()
        for column in range(header.count()):
            self.view.setColumnHidden(column, column not in columns)
        for position, column in enumerate(columns):
            header.moveSection(header.visualIndex(column), position)
        self.sync()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.LayoutRequest):
            self.sync()
        return False

    def sync(self):
        from shiboken6 import isValid
        if not isValid(self.table) or not isValid(self.view):
            return
        t, v = self.table, self.view
        for c in self.columns:
            v.setColumnWidth(c, t.columnWidth(c))
        for r in range(t.rowCount()):
            v.setRowHeight(r, t.rowHeight(r)); v.setRowHidden(r, t.isRowHidden(r))
        left = t.verticalHeader().width() if t.verticalHeader().isVisible() else 0
        width = sum(t.columnWidth(c) for c in self.columns) + 2 * t.frameWidth()
        v.setGeometry(left, 0, width, t.viewport().height() + t.horizontalHeader().height() + 2*t.frameWidth())
        v.horizontalHeader().setFixedHeight(t.horizontalHeader().height())
        v.show(); v.raise_()


def install_review(host):
    row = QHBoxLayout()
    row.addWidget(label('核对范围'))
    host.review_filter = QComboBox()
    host.review_filter.addItems(['全部门店', '阻断：失败 / 待重算', '待核：数据 / 缺价 / 最低持有', '已完成可核对'])
    row.addWidget(host.review_filter)
    host.review_hint = label('', 'muted')
    row.addWidget(host.review_hint, 1)
    host.overview_page.layout().insertLayout(4, row)
    host.fixed_overview = FixedColumns(host.overview)
    host.review_filter.currentIndexChanged.connect(lambda *_: refresh_review(host))


def refresh_review(host):
    if hasattr(host, 'daily_desk'):
        host.daily_desk.review.filter()
        return
    if not hasattr(host, 'review_filter'):
        return
    selected = (None, 'blocking', 'review', 'ready')[host.review_filter.currentIndex()]
    counts = dict.fromkeys(('blocking', 'review', 'pending', 'ready'), 0)
    visible = 0
    from scheduled_snapshots import fields_for
    for i, store in enumerate(host.overview_codes):
        state=host.states[store]['state']
        kind = business_flow.review_state(state, fields_for(host.results,store) if state=='已完成' else None)
        counts[kind] += 1
        show = selected is None or kind == selected or selected == 'ready' and kind == 'review'
        host.overview.setRowHidden(i, not show)
        visible += show
    host.review_hint.setText(f"显示 {visible} / {len(host.overview_codes)} 店；阻断 {counts['blocking']} 店，待核 {counts['review']} 店。正常预算未满足不算阻断；导出范围仍由原导出窗口选择。")
    host.fixed_overview.sync()
