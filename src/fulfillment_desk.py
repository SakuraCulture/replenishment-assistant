"""One main-window workspace for the existing order and allocation views."""
from contextlib import contextmanager

from PySide6.QtCore import QDate, QSignalBlocker, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QVBoxLayout, QWidget

import display_settings
from console_layout import ResponsiveGrid, WorkspaceStack
from daily_desk import row
from fulfillment_layout import TITLES
from history_tasks import HistoryReader
from ui_controls import button


STAGES = tuple(TITLES)
GUIDANCE = {
    None: '按门店或单号找仓单，查看当前环节。勾选后按下一步办理，筛选外的单不会一起执行。',
    'return': '收到门店完整回传后导入并核对。空白和缺行按不要货处理，未收到整单继续等待。',
    'operations': '勾选有回传的仓单，采用回传或调整运营需求。确认签发后准备库存分配。',
    'jst': '勾选仓单 → 预览并确认分配 → 核对聚水潭下单。已有线上号先核对原单，避免重复导入。',
    'payment': '先核对实际付款凭据，再确认翱象采购预览。已有采购任务请查原任务，勿重复上传。',
    'receipt': '按最终关联的翱象采购单核对实收。未到货继续等待，分次到货沿用同一采购单。',
    'history': '核对结束原因和历史单据。无可供的日常仓单保留缺口，下轮按新资料重新计算。',
}


class FulfillmentDesk(QWidget):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.setObjectName('fulfillmentDesk')
        self.reader = HistoryReader(host.work_repository.path, host.repository.folder / 'lifecycle_index.sqlite3', self)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(400)
        self.save_timer.timeout.connect(self.save_preferences)
        self.pages = {}
        self.task_actions_added = False
        self.stage = None
        self.task_dialog = QDialog(host)
        self.task_dialog.setWindowTitle('订单履约作业')
        self.task_dialog.resize(750, 220)
        self.task_layout = QVBoxLayout(self.task_dialog)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.nav = {}
        for key in STAGES:
            control = button(TITLES[key], lambda checked=False, s=key: self.navigate(s))
            control.setObjectName('fulfillmentStep')
            self.nav[key] = control
        layout.addWidget(ResponsiveGrid(list(self.nav.values()), 7, 87, spacing=3))
        from ui_controls import label
        self.guidance = label('', 'consoleNote')
        self.guidance.setObjectName('dailyStageGuide')
        self.guidance.setWordWrap(True)
        layout.addWidget(self.guidance)
        self.stack = WorkspaceStack()
        layout.addWidget(self.stack, 1)
        self.get_page(None)
        self.mark_stage(None)

    @property
    def pref(self):
        preferences = QApplication.instance().reading_settings
        saved = preferences.get('fulfillment_layout')
        if not isinstance(saved, dict):
            saved = preferences['fulfillment_layout'] = {}
        if not isinstance(saved.get('columns'), dict):
            saved['columns'] = {}
        return saved

    def save_preferences(self):
        try:
            display_settings.save()
        except OSError as exc:
            self.host.statusBar().showMessage('订单履约布局暂未保存 · ' + str(exc), 5000)

    @property
    def current(self):
        return self.pages[self.stage]

    def get_page(self, stage):
        if stage in self.pages:
            return self.pages[stage]
        if stage == 'jst':
            from jst_results_ui import ResultsPage
            page = ResultsPage(self.host, parent=self.stack, desk=self)
            page.query_on_enter = True
        else:
            from lifecycle_home_ui import LifecycleWidget
            page = LifecycleWidget(self.host, None if stage == 'history' else stage, parent=self.stack,
                                   desk=self, history=stage == 'history')
        self.pages[stage] = page
        self.stack.addWidget(page)
        return page

    @contextmanager
    def opening(self, title):
        """Acknowledge user navigation before the first lazy page or scope read."""
        guide = self.guidance
        previous = guide.text(), guide.accessibleName()
        prompt = f'正在打开{title} · 正在读取本地记录'
        guide.setText(prompt)
        guide.setAccessibleName(prompt)
        # Repaint just this existing label. Do not yield to other clicks while
        # building the destination or carrying the source filters across.
        guide.repaint()
        try:
            yield
        finally:
            # A successful switch installs its own guide. If entry failed or
            # the user opened a separate dialog, restore the previous text.
            if not self.host.closing and guide.text() == prompt:
                guide.setText(previous[0])
                guide.setAccessibleName(previous[1])

    def navigate(self, stage):
        if self.host.closing or stage == self.stage or stage not in STAGES:
            return
        if self.current is self.pages.get('jst') and self.current.reviewing:
            return
        with self.opening(TITLES[stage]):
            self.switch(stage)

    def mark_stage(self, stage):
        self.stage = stage
        text = TITLES[stage] + '  ·  ' + GUIDANCE[stage]
        if stage is None and self.current.layout_bridge.signed_batch:
            text = self.current.layout_bridge.batch_guide()
        self.guidance.setText(text)
        self.guidance.setAccessibleName(text)
        for key, control in self.nav.items():
            control.setProperty('current', key == stage)
            control.style().unpolish(control)
            control.style().polish(control)

    def update_nav_counts(self, counts):
        for key in ('return', 'operations', 'jst', 'payment', 'receipt'):
            self.nav[key].setText(f"{TITLES[key]}  {counts.get(key, 0)}")
        self.update_history_count(counts.get('finished',0))
        for key in ('return','operations','payment','receipt'):
            self.nav[key].setToolTip('按业务日期、仓库、订单类型和搜索条件汇总')

    def update_history_count(self, count):
        control = self.nav['history']
        control.setText(f"{TITLES['history']}  {count}" if count else TITLES['history'])
        control.setToolTip('最近查询范围内已结束的仓单数' if count else '查看已结束的历史仓单')

    def scope_of(self, page):
        if page is self.pages.get('jst'):
            return (*page.date_range(), page.warehouse.currentText(), page.order_kind, page.search.text())
        return (page.start.text().strip(), page.end.text().strip(), page.warehouse_filter.currentText(),
                page.order_kind.currentData(), page.search.text())

    def apply_scope(self, page, scope):
        start, end, warehouse, kind, search = scope
        if page is self.pages.get('jst'):
            with QSignalBlocker(page.day), QSignalBlocker(page.end), QSignalBlocker(page.warehouse), QSignalBlocker(page.search):
                for editor, value in ((page.day, start), (page.end, end)):
                    editor.setDate(QDate.fromString(value, 'yyyy-MM-dd') if value else editor.minimumDate())
                page.warehouse.setCurrentText(warehouse)
                page.search.setText(search)
            page.order_kind = kind
            page.desk_layout.set_kind(kind)
            return
        with QSignalBlocker(page.warehouse_filter), QSignalBlocker(page.order_kind), QSignalBlocker(page.search):
            page.start.setText(start)
            page.end.setText(end)
            page.warehouse_filter.setCurrentText(warehouse)
            page.order_kind.setCurrentIndex(page.order_kind.findData(kind))
            page.search.setText(search)

    def switch(self, stage, *, source=None, heads=None, independent=False, batch_id=None,
               prepare_payment=False, strict=False, allocate=False, signed_batch=False, order_gid=None):
        if self.host.closing or stage not in STAGES:
            return
        old = self.current
        if old is self.pages.get('jst') and old.reviewing:
            return
        target = self.get_page(stage)
        if target is old and source is None and heads is None and not batch_id and not independent:
            return
        if target is self.pages.get('jst') and (target.worker or target.reviewing):
            if heads is not None or batch_id or independent:
                QMessageBox.information(self, '库存分配正在作业', '可查看本次作业状态。请在作业结束后再切换分配范围。')
            self.stack.setCurrentWidget(target)
            self.mark_stage(stage)
            return
        if old is not target and old is not self.pages.get('jst') and self.reader.active is not None:
            self.reader.cancel()
            old.needs_query = True

        # A view switch carries common filters, never the current row selection.
        # Returning to the overview restores its own separate filters and page.
        if independent:
            kind = 'normal_model'
            if heads:
                kinds = {h.get('kind', 'normal_model') for h in heads}
                kind = kinds.pop() if len(kinds) == 1 else 'all'
            scope = ('', '', '全部仓', kind, '')
        elif (stage in (None, 'history') or stage == 'jst' and target.batch_id and source is None
              or getattr(target, 'strict_scope', False) and source is None and heads is None):
            scope = self.scope_of(target)
        else:
            scope = self.scope_of(source or old)
        changed = scope != self.scope_of(target)
        if changed:
            self.apply_scope(target, scope)
        if stage is None and (heads is not None or independent):
            target.layout_bridge.use_signed_batch(signed_batch)
        self.stack.setCurrentWidget(target)
        self.mark_stage(stage)
        if stage == 'jst':
            if heads is not None or independent or batch_id or changed:
                target.batch_id = batch_id
                target.scope = list(heads) if heads is not None else None
                target.strict_scope = strict
                target.scope_btn.setVisible(target.scope is not None)
                target.auto_payment_scope = None
                target.auto_allocate = allocate
                if strict:
                    with QSignalBlocker(target.desk_layout.orders):
                        target.desk_layout.orders.setCurrentIndex(0)
                target.day_changed(order_gid=order_gid)
                if heads:
                    from jst_results import key
                    target.chosen = {key(h) for h in heads}
                    if prepare_payment:
                        target.auto_payment_scope = set(target.chosen)
            elif target.query_on_enter or not target.reading:
                target.refresh_list()
            target.query_on_enter = False
            return

        if heads is not None or independent:
            target.fixed_scope = list(heads) if heads is not None else None
            target.strict_scope = strict
            with QSignalBlocker(target.status):
                target.status.setCurrentIndex(target.layout_bridge.query_bar.default_status())
            target.layout_bridge.choose_group('all' if heads or stage is None else 'pending')
            target.checked.clear()
            target.initial_selection = bool(heads and (stage or strict) and not signed_batch)
            if independent and stage is None:
                target.checked.clear()
            changed = True
        # A remembered empty subfilter must not hide work behind a positive
        # badge. Fallback applies only once, on stage entry, never on filtering.
        if stage == 'payment' and heads is None and source is None and not independent:
            target.align_payment_entry = True
        # Only use measurements from a request that is still on screen.
        target.query(keep_page=not changed, reuse=not getattr(self.host, 'tracking_stale', False))

    def platform_changed(self):
        """Refresh local stage counts after a lookup/import. Never launch a new allocation."""
        h = self.host
        h.tracking_stale = True
        if h.closing:
            return
        if hasattr(h, 'home_tasks'):
            h.home_tasks.invalidate()
        if not self.isVisible():
            return
        page = self.current
        if self.stage == 'jst':
            if page.worker or page.reviewing:
                page.query_on_enter = True
                return
            page.refresh_list()
        else:
            page.query(keep_page=True)
        h.tracking_stale = False

    def review_received(self):
        self.task_dialog.hide()
        self.host.jst_fulfillment_runner.open_review()

    def open_handoff(self, stage, heads, *, allocate=False, signed_batch=False):
        if not heads:
            return
        self.host.tracking_tabs.setCurrentIndex(0)
        self.switch(stage, heads=heads, independent=True, strict=True, allocate=allocate, signed_batch=signed_batch)
        self.host.show_section(3)

    def open_home(self, stage, heads=None, *, batch_id=None, unfinished=False):
        self.host.tracking_tabs.setCurrentIndex(0)
        self.switch(stage, heads=heads, independent=True, batch_id=batch_id)
        self.host.show_section(3)
        if stage is None and unfinished and heads is None:
            self.current.all_pending()

    def overview(self):
        self.switch(None)

    def entered(self):
        if self.host.tracking_tabs.currentIndex() != 0:
            return
        stale = getattr(self.host, 'tracking_stale', False)
        self.host.tracking_stale = False
        shown = self.current
        if self.stage == 'jst':
            if stale or shown.data is None and not shown.reading:
                shown.refresh_list()
        elif shown.needs_query or getattr(shown, 'applied_request', None) is None or stale:
            shown.query(keep_page=True, reuse=not stale)

    def open_tasks(self):
        if not self.task_actions_added:
            self.task_actions_added = True
            self.task_layout.addLayout(row(
                button('全部自动下单任务', lambda: self.get_page('jst').open_tasks_for(None)),
                button('翱象批次作业', self.host.aoxiang_workflows.open_queue),
                button('核对回读付款资料', self.review_received)))
            self.task_layout.addWidget(button('关闭', self.task_dialog.reject))
        self.task_dialog.show()
        self.task_dialog.raise_()

    def open_auto_tasks(self):
        if not self.host.closing:
            with self.opening('自动下单任务'):
                self.get_page('jst').auto_tasks(source=self.current)

    def prepare_close(self):
        allocation = self.pages.get('jst')
        if allocation is not None and allocation.worker:
            # Keep the owning page and original export receipt alive to its
            # safe cancellation boundary, just as the old results dialog did.
            allocation.close_host_when_finished = True
            allocation.stop()
            return False
        return True

    def close_readers(self):
        if self.save_timer.isActive():
            self.save_timer.stop()
            self.save_preferences()
        self.reader.shutdown()
        allocation = self.pages.get('jst')
        if allocation is not None:
            allocation.shutdown()
