"""Desktop entry points for report plans, prerequisites and persistent runs."""
from pathlib import Path
import sqlite3
import threading
import uuid
from unicodedata import normalize

from PySide6.QtCore import QDate, QObject, QSignalBlocker, Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QDialog, QFileDialog, QFormLayout,
                               QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QSpinBox,
                               QTabWidget, QTimeEdit, QVBoxLayout, QWidget)

from aoxiang_ui_common import Call
import business_daily_sources as sources
import export_locations
from scheduled_ui import fill, table
from stockout_common import today
from timed_exports import DATABASE, KINDS, ORDER_REPORTS, STATES, Repository, Runner, plan_value, preview
from timed_report_services import Reports
from ui_controls import button, label
from unattended_resources import configured


def _date(value):
    result = QDateEdit(QDate.fromString(value, 'yyyy-MM-dd'))
    result.setCalendarPopup(True)
    result.setDisplayFormat('yyyy-MM-dd')
    return result


def _day(widget):
    return widget.date().toString('yyyy-MM-dd')


def _open(path):
    if not Path(path).exists():
        raise ValueError('文件或目录已被移动：' + str(path))
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


class Manager(QObject):
    def __init__(self, host, nav):
        super().__init__(host)
        self.host = host
        self.root = Path(host.repository.folder)
        self.repo = Repository(self.root / DATABASE)
        self.backend = Reports(self.root)
        self.reader = self.worker = self.window = self.active = None
        self.yield_retry = False
        self.cancel = None
        self.closing = self.recovered = False
        self.selected_run = None
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh_visible)
        self.timer.start()
        nav.insertWidget(len(host.top_nav), button('定时工作台', self.open))

    def open(self):
        if self.window is None:
            self.window = Workbench(self)
            self.window.tabs.setCurrentIndex(1)
        self.window.show()
        self.window.raise_()
        self.window.refresh()
        return self.window

    def open_schedules(self):
        window=self.open()
        window.tabs.setCurrentIndex(1)
        return window.plan_panel

    def edit(self, report_type=None, scope=None, dates=None, *, existing=None, manual=False):
        if not manual:
            panel=self.open_schedules()
            if report_type is None:
                panel.edit(existing)
                return
            dialog=PlanEditor(self,report_type,scope,dates,existing,False,capture=True)
            if dialog.exec()==QDialog.DialogCode.Accepted:
                panel.edit(initial={'kind':'report','id':uuid.uuid4().hex,'enabled':True,
                                    'name':dialog.captured['name'],'retry':dialog.retry.isChecked(),
                                    'spec':dialog.captured})
            return
        dialog = PlanEditor(self, report_type, scope, dates, existing, manual)
        dialog.exec()
        if dialog.run_id:
            self.selected_run = dialog.run_id
            self.open().tabs.setCurrentIndex(0)
        elif self.window:
            self.window.refresh()
        self.poll()

    def _start(self, rid, *, ready_basis=None):
        self.cancel = threading.Event()
        self.yield_retry = False
        self.active = rid
        from catalog_session_ui import manager as catalog_manager
        resources = catalog_manager(self.host).resources if configured(self.root) else None
        task = Call(lambda _: Runner(self.repo, self.backend, self.cancel, resources=resources,
                                     yielding=lambda:self.yield_retry).execute(rid,ready_basis=ready_basis), self)
        self.worker = task
        def done():
            self.worker = self.active = None
            task.deleteLater()
            if self.window and self.window.isVisible():
                self.window.refresh()
            if self.closing:
                QTimer.singleShot(0, self.host.close)
            else:
                self.poll()
        task.finished.connect(done)
        task.start()

    def poll(self):
        self.host.scheduled.poll()

    def refresh_visible(self):
        if self.window and self.window.isVisible():
            self.window.refresh()

    def pause(self, rid):
        if self.active == rid:
            self.cancel.set()
        else:
            self.repo.request(rid, pause=True)

    def prepare_close(self):
        self.closing = True
        self.timer.stop()
        if self.cancel and self.worker:
            self.cancel.set()
        return not self.reader and not self.worker

    def resume_after_cancelled_close(self):
        self.closing = False
        self.timer.start()

    def original_stockout(self, schedule=False):
        entry = self.host.stockout_hub
        entry.enter()
        if schedule and entry.page:
            self.open_schedules()


class ReportStorePicker(QDialog):
    def __init__(self, parent, names, selected):
        super().__init__(parent)
        self.codes = []
        self.setWindowTitle('选择报表门店')
        self.resize(640, 490)
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索门店名称或编码')
        self.search.setAccessibleName('搜索门店名称或编码')
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.listing = QListWidget()
        self.listing.setAccessibleName('可勾选门店')
        self.listing.setAlternatingRowColors(True)
        layout.addWidget(self.listing, 1)

        chosen = set(selected)
        codes = dict.fromkeys([*selected, *sorted(names, key=lambda code:(names[code].casefold(), code))])
        self.items = []
        for code in codes:
            name = names.get(code) or '名称未留存'
            text = f'{name} · {code}' if name != code else code
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, code)
            item.setToolTip(text)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if code in chosen else Qt.CheckState.Unchecked)
            self.listing.addItem(item)
            self.items.append(item)

        row = QHBoxLayout()
        self.select_filtered = button('勾选当前筛选', lambda: self.set_checks(True))
        self.clear_selection = button('清空勾选', lambda: self.set_checks(False))
        row.addWidget(self.select_filtered)
        row.addWidget(self.clear_selection)
        self.count = label('', 'muted')
        row.addWidget(self.count, 1)
        layout.addLayout(row)
        actions = QHBoxLayout()
        actions.addWidget(button('使用全部门店', self.use_all))
        actions.addStretch()
        actions.addWidget(button('取消', self.reject))
        self.apply = button('采用所选门店', self.use_checked, True)
        actions.addWidget(self.apply)
        layout.addLayout(actions)
        from joined_filter_ui import list_filter
        self.joined=list_filter('timed.report.shops',self,layout,self.listing,self.search,callback=self.update_count,
            record=lambda item:(names.get(item.data(Qt.ItemDataRole.UserRole)),item.data(Qt.ItemDataRole.UserRole)))
        self.listing.itemChanged.connect(self.update_count)
        self.update_count()
        self.search.setFocus()

    def filter(self, text):
        if self.search.text()!=text: self.search.setText(text)
        else: self.joined.refresh_rows()

    def checked(self):
        return [item.data(Qt.ItemDataRole.UserRole) for item in self.items
                if item.checkState() == Qt.CheckState.Checked]

    def set_checks(self, checked):
        with QSignalBlocker(self.listing):
            for item in self.items:
                if not checked or not item.isHidden():
                    item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.update_count()

    def update_count(self):
        selected = len(self.checked())
        visible = sum(not item.isHidden() for item in self.items)
        self.count.setText(f'已勾选 {selected} 家 · 显示 {visible} 家' if self.items else '暂无可选门店')
        self.select_filtered.setEnabled(visible > 0)
        self.clear_selection.setEnabled(selected > 0)
        self.apply.setEnabled(selected > 0)

    def use_checked(self):
        self.codes = self.checked()
        if self.codes:
            self.accept()

    def use_all(self):
        self.codes = []
        self.accept()


class PlanEditor(QDialog):
    def __init__(self, manager, report_type, scope, dates, existing, manual, *, capture=False, parent=None):
        super().__init__(parent or manager.host)
        self.manager, self.existing, self.run_id = manager, existing, None
        self.capture=capture
        self.captured=None
        self.request_id = uuid.uuid4().hex
        self.scope = (existing or {}).get('scope') or scope or {}
        query = self.scope.get('query') or {}
        self.fixed_order_scope = bool(self.scope.get('orders') or query.get('orders') or query.get('as_of'))
        existing = existing or {}
        self.setWindowTitle('报表作业范围' if capture else '立即导出' if manual else '定时导出安排')
        self.resize(760, 470 if capture else 685)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.kind = QComboBox()
        for key, title in KINDS.items():
            self.kind.addItem(title, key)
        self.kind.setCurrentIndex(self.kind.findData(existing.get('type', report_type or 'business_daily')))
        self.kind.setEnabled(report_type is None and not existing)
        form.addRow('报表', self.kind)
        self.name = QLineEdit(existing.get('name', self.kind.currentText()))
        form.addRow('安排名称', self.name)
        self.rule = QComboBox()
        for code, title in (('fixed', '固定日期'), ('today', '计划当天'), ('yesterday', '计划前一天'), ('last7', '截至前一天近7天')):
            self.rule.addItem(title, code)
        date_rule = 'fixed' if self.fixed_order_scope else existing.get('date_rule', 'fixed' if manual else 'yesterday')
        self.rule.setCurrentIndex(self.rule.findData(date_rule))
        self.rule.setEnabled(not self.fixed_order_scope)
        form.addRow('业务日期规则', self.rule)
        start, end = existing.get('dates') or dates or (today(), today())
        if self.fixed_order_scope:
            start, end = query.get('from', start), query.get('to', end)
        self.start, self.end = _date(start), _date(end)
        self.start.setEnabled(not self.fixed_order_scope)
        self.end.setEnabled(not self.fixed_order_scope)
        day_row = QHBoxLayout()
        day_row.addWidget(self.start)
        day_row.addWidget(label('至'))
        day_row.addWidget(self.end)
        form.addRow('固定业务日期', day_row)
        def show_fixed_dates():
            form.setRowVisible(day_row, self.rule.currentData() == 'fixed')
        show_fixed_dates()
        self.rule.currentIndexChanged.connect(show_fixed_dates)

        self.report_store_codes = list(query.get('stores') or ())
        self.report_store_names = {}
        self.report_stores = QWidget()
        stores_row = QHBoxLayout(self.report_stores)
        stores_row.setContentsMargins(0, 0, 0, 0)
        self.report_store_summary = label('', 'muted')
        self.report_store_summary.setAccessibleName('经营报表门店范围')
        stores_row.addWidget(self.report_store_summary, 1)
        self.choose_stores = button('选择门店', self.choose_report_stores)
        self.choose_stores.setAccessibleName('选择经营报表门店')
        stores_row.addWidget(self.choose_stores)
        self.update_report_store_summary()
        form.addRow('门店范围', self.report_stores)
        self.report_warehouse = QComboBox()
        for code, title in (('', '全部仓'), ('山东仓', '山东仓'), ('河北仓', '河北仓')):
            self.report_warehouse.addItem(title, code)
        self.report_warehouse.setCurrentIndex(max(0, self.report_warehouse.findData(query.get('warehouse') or '')))
        self.report_warehouse.setAccessibleName('经营报表供货仓')
        form.addRow('供货仓', self.report_warehouse)
        from analytics_lifecycle_scope import OPTIONS
        self.report_lifecycle = QComboBox()
        for code, title in OPTIONS:
            self.report_lifecycle.addItem(title, code)
        self.report_lifecycle.setCurrentIndex(max(0, self.report_lifecycle.findData(query.get('lifecycle_from', ''))))
        self.report_lifecycle.setAccessibleName('经营报表生命周期范围')
        form.addRow('生命周期范围', self.report_lifecycle)
        for widget in (self.report_stores, self.report_warehouse, self.report_lifecycle):
            widget.setEnabled(not self.fixed_order_scope)

        self.clock = QTimeEdit(QTime.fromString(existing.get('time', '08:30'), 'HH:mm'))
        self.clock.setDisplayFormat('HH:mm')
        form.addRow('开始时间（北京时间）', self.clock)
        self.repeat = QComboBox()
        self.repeat.addItem('每周所选日', 'weekly')
        self.repeat.addItem('仅指定日期', 'once')
        self.repeat.setCurrentIndex(self.repeat.findData(existing.get('kind', 'weekly')))
        form.addRow('重复方式', self.repeat)
        week = QHBoxLayout()
        self.weekdays = []
        for i, name in enumerate('一二三四五六日'):
            field = QCheckBox('周' + name)
            field.setChecked(i in existing.get('weekdays', range(7)))
            self.weekdays.append(field)
            week.addWidget(field)
        form.addRow('每周执行日', week)
        self.once = _date(existing.get('date', today()))
        form.addRow('执行日期', self.once)
        self.wait = QSpinBox()
        self.wait.setRange(1, 1440)
        self.wait.setValue(existing.get('wait_minutes', 30))
        self.wait.setSuffix(' 分钟')
        form.addRow('最多等待', self.wait)
        self.partial = QCheckBox('以已覆盖的所选范围交付参考文件')
        self.partial.setChecked(existing.get('partial', False))
        form.addRow('覆盖不足', self.partial)
        if capture:
            for widget in (self.clock,self.repeat,self.once):form.setRowVisible(widget,False)
            form.setRowVisible(week,False)
            self.retry=QCheckBox('正常作业完成后，自动沿原任务补跑一次')
            form.addRow('失败处理',self.retry)
        path = QHBoxLayout()
        self.folder = QLineEdit(existing.get('directory') or export_locations.initial_directory(manager.host))
        path.addWidget(self.folder, 1)
        path.addWidget(button('选择目录', self.choose))
        form.addRow('输出目录', path)
        self.scope_label = label(self.describe(), 'muted')
        self.scope_label.setWordWrap(True)
        layout.addWidget(self.scope_label)
        self.note = QPlainTextEdit()
        self.note.setReadOnly(True)
        self.note.setMaximumHeight(130)
        self.note.setVisible(not capture)
        layout.addWidget(self.note)
        controls = QHBoxLayout()
        self.ready = button('立即导出', lambda:self.save('manual'), manual)
        if not capture:controls.addWidget(self.ready)
        self.materials = button('日报资料', self.materials_for_day)
        controls.addWidget(self.materials)
        self.previous_kind = self.kind.currentData()
        def show_report_fields():
            kind = self.kind.currentData()
            if self.name.text() == KINDS.get(self.previous_kind):
                self.name.setText(self.kind.currentText())
            self.previous_kind = kind
            analytics = kind in ORDER_REPORTS
            for widget in (self.report_stores, self.report_warehouse, self.report_lifecycle):
                form.setRowVisible(widget, analytics)
            form.setRowVisible(self.partial, not analytics)
            self.materials.setVisible(kind == 'business_daily')
            self.scope_label.setText(self.describe())
        show_report_fields()
        self.kind.currentIndexChanged.connect(show_report_fields)
        if capture:
            controls.addWidget(button('取消',self.reject))
            controls.addWidget(button('采用报表设置',lambda:self.save('capture'),True))
        else:
            controls.addWidget(button('预览未来三次', self.refresh_preview))
            controls.addWidget(button('保存草稿', lambda:self.save('draft')))
            controls.addWidget(button('保存并启用', lambda:self.save('enable'), not manual))
        layout.addLayout(controls)
        if not capture:self.refresh_preview()

    def describe(self):
        if self.scope.get('orders'):
            return '指定原仓单 ' + '、'.join(self.scope['orders'][:6]) + f'，共 {len(self.scope["orders"])} 单'
        if self.scope.get('mode'):
            names = {'store': '门店', 'warehouse': '大仓', 'both': '门店和大仓'}
            warehouses = self.scope['warehouse_query'].get('filters', {}).get('warehouse') or ['山东仓', '河北仓']
            return f'{names[self.scope["mode"]]}范围。所选大仓为' + '、'.join(warehouses)
        if self.kind.currentData() in ORDER_REPORTS:
            query = self.scope.get('query') or {}
            retained = [title + str(query[key]) for key, title in
                        (('search', '关键词 '), ('category', '分类组 '), ('group', '商品属性 '), ('as_of', '历史截至 '))
                        if query.get(key)]
            return ' · '.join(retained) if retained else '运行时锁定本轮订单版本。'
        return '执行时按保存的报表条件锁定当次资料与范围。'

    def update_report_store_summary(self):
        codes = self.report_store_codes
        self.report_store_summary.setText(f'已选 {len(codes)} 家门店' if codes else '全部门店')
        self.report_store_summary.setToolTip('\n'.join(
            f'{self.report_store_names[code]} · {code}' if self.report_store_names.get(code)
            and self.report_store_names[code] != code else code for code in codes))

    def choose_report_stores(self):
        from business_ui import run
        from order_analytics import report_store_names
        from replenishment_plans import available
        from runtime_support import Cancelled

        host = self.manager.host
        try:
            names = run(self, report_store_names,
                        (host.work_repository.path, available(host)), '读取本机门店名单')
        except Cancelled:
            return
        except Exception as exc:
            self.note.setPlainText(str(exc))
            self.note.show()
            return
        dialog = ReportStorePicker(self, names, self.report_store_codes)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.report_store_codes = dialog.codes
                self.report_store_names = names
                self.update_report_store_summary()
        finally:
            dialog.deleteLater()

    def choose(self):
        value = QFileDialog.getExistingDirectory(self, '选择本次导出位置', self.folder.text())
        if value:
            self.folder.setText(value)

    def materials_for_day(self):
        dialog = Materials(self, self.manager.root, _day(self.end))
        dialog.exec()

    def value(self, enabled=False):
        scope = dict(self.scope)
        report_type = self.kind.currentData()
        if report_type in ORDER_REPORTS:
            query = dict(scope.get('query') or {})
            query.update(
                stores=list(self.report_store_codes),
                warehouse=self.report_warehouse.currentData(),
                lifecycle_from=self.report_lifecycle.currentData(),
            )
            scope['query'] = query
        if report_type == 'stockout' and not scope:
            from stockout_views import defaults as store_defaults
            from warehouse_stockout_views import defaults as warehouse_defaults
            scope = {'mode': 'both', 'store_query': {}, 'warehouse_query': {},
                     'store_combinations': store_defaults()['combinations'],
                     'warehouse_combinations': warehouse_defaults()['combinations'], 'include_detail': False}
        return plan_value({'name': self.name.text(), 'type': report_type, 'date_rule': self.rule.currentData(),
                           'dates': [_day(self.start), _day(self.end)], 'time': self.clock.time().toString('HH:mm'),
                           'kind': self.repeat.currentData(), 'date': _day(self.once),
                           'weekdays': [n for n, field in enumerate(self.weekdays) if field.isChecked()],
                           'wait_minutes': self.wait.value(), 'directory': self.folder.text(),
                           'partial': self.partial.isChecked() and report_type not in ORDER_REPORTS,
                           'scope': scope, 'enabled': enabled})

    def refresh_preview(self):
        try:
            rows = preview(self.value(), self.manager.repo.clock())
            lines = [f'{r["time"][:16].replace("T"," ")}  ·  {" 至 ".join(dict.fromkeys(r["dates"]))}\n{r["name"]}'
                     for r in rows]
            self.note.setPlainText('\n'.join(lines) if lines else '所选时间之后没有执行时点')
        except (KeyError, ValueError) as exc:
            self.note.setPlainText(str(exc))

    def save(self, mode):
        try:
            p = self.value(mode == 'enable')
            if mode == 'capture':
                self.captured=p
            elif mode == 'manual':
                self.run_id = self.manager.repo.manual(p, self.request_id)['id']
            else:
                self.manager.repo.save_plan(p, self.existing)
            self.accept()
        except Exception as exc:
            self.note.setPlainText(str(exc))
            self.note.show()


class Workbench(QDialog):
    def __init__(self, manager):
        super().__init__(manager.host)
        self.manager = manager
        self.offset = 0
        self.setWindowTitle('定时工作台')
        self.resize(1160, 750)
        layout = QVBoxLayout(self)
        shortcuts = QHBoxLayout()
        shortcuts.addWidget(button('缺货分析', manager.original_stockout))
        shortcuts.addStretch()
        shortcuts.addWidget(button('刷新', self.refresh))
        layout.addLayout(shortcuts)
        parallel = QCheckBox('资源充足时允许独立浏览器与本地作业并行')
        parallel.setChecked(configured(manager.root))
        parallel.toggled.connect(lambda value:self.guard(lambda:self.set_parallel(parallel,value)))
        layout.addWidget(parallel)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        run_page, plan_page, collect_page = QWidget(), QWidget(), QWidget()
        self.tabs.addTab(run_page, '报表与成品')
        self.tabs.addTab(plan_page, '执行计划')
        self.tabs.addTab(collect_page, '全部运行')
        run_layout, plan_layout = QVBoxLayout(run_page), QVBoxLayout(plan_page)
        self.runs = table(['原定时点', '业务日', '安排', '报表', '状态', '当前阶段 / 缺项'])
        from timed_task_plan_ui import PlansPanel
        self.plan_panel=PlansPanel(manager,plan_page)
        from joined_filter_ui import bind_cells,table_titles
        from joined_filter import Field
        self.joined=bind_cells('timed.report.runs',self,run_layout,self.runs,table_titles(self.runs),
            self.search_runs,compact=True,mapping={0:Field('time','原定日期','date'),1:Field('business','业务日范围')},
            scope='仅查看 · 执行仍按原运行号')
        run_layout.addWidget(self.runs, 1)
        plan_layout.addWidget(self.plan_panel, 1)
        self.runs.itemSelectionChanged.connect(self.select)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(130)
        run_layout.addWidget(self.detail)
        actions = QHBoxLayout()
        self.run_actions = {}
        for title, fn in (('查看缺项', self.show_missing), ('补日报资料', self.supply), ('暂停本次', self.pause),
                          ('继续原运行', self.resume), ('按新资料另跑', self.repeat), ('打开成品', self.open_file),
                          ('打开目录', self.open_folder)):
            control = button(title, lambda checked=False, call=fn:self.guard(call), title == '继续原运行')
            self.run_actions[title] = control
            actions.addWidget(control)
        self.set_run_actions()
        run_layout.addLayout(actions)
        paging = QHBoxLayout()
        paging.addWidget(button('上一页', lambda:self.turn(-50)))
        paging.addWidget(button('下一页', lambda:self.turn(50)))
        paging.addStretch()
        paging.addWidget(button('新建立即导出', lambda:manager.edit(manual=True)))
        run_layout.addLayout(paging)
        collect_layout=QVBoxLayout(collect_page)
        self.collect_runs=table(['类别','业务日 / 原时点','状态','阶段 / 下一步','原运行号'])
        self.collect_filter=bind_cells('timed.collect',self,collect_layout,self.collect_runs,
              table_titles(self.collect_runs),self.search_collections,compact=True,deferred=True,
              cancellable=True, mapping={4:Field('run_id','原运行号','code')},
              scope='默认展示近期运行 · 组合筛选查完整记录 · 按原运行号办理')
        from product_catalog_tasks import LatestRead
        self.collect_loader=LatestRead(self)
        self.collect_loader.ready.connect(self.collections_loaded)
        self.collect_loading=None
        self.collect_again=False
        self.collection_data,self.collect_rows=[],[]
        self.collection_offset=0
        collect_layout.addWidget(self.collect_runs,1)
        collect_actions=QHBoxLayout()
        self.collection_page=label('','muted')
        self.collection_prev=button('上一页',lambda:self.collection_turn(-100))
        self.collection_next=button('下一页',lambda:self.collection_turn(100))
        for w in (self.collection_page,self.collection_prev,self.collection_next):collect_actions.addWidget(w)
        collect_actions.addStretch()
        collect_actions.addWidget(button('打开原工作页',lambda:self.guard(self.open_collection)))
        collect_actions.addWidget(button('暂停本次',lambda:self.guard(lambda:self.control_collection(True))))
        collect_actions.addWidget(button('继续原运行',lambda:self.guard(lambda:self.control_collection(False))))
        collect_layout.addLayout(collect_actions)
        self.tabs.currentChanged.connect(lambda index:self.guard(self.refresh_collections) if index==2 else None)
        self.note = label('应用保持运行时按北京时间触发。关闭工作台后可返回查看同一运行。', 'muted')
        layout.addWidget(self.note)

    def guard(self, fn):
        try:
            fn()
        except Exception as exc:
            self.note.setText(str(exc))

    def set_parallel(self, checkbox, value):
        from unattended_resources import configure
        if not self.manager.host.scheduled.owner or getattr(self.manager.host,'readonly',False):
            checkbox.blockSignals(True)
            checkbox.setChecked(configured(self.manager.root))
            checkbox.blockSignals(False)
            raise ValueError('请在持有定时执行权的窗口修改并行设置')
        configure(self.manager.root,value)
        self.note.setText('新作业将按机器余量领取资源。当前作业继续安全完成。' if value else
                          '新作业恢复串行。已领取的作业继续安全完成。')

    def refresh(self):
        if self.joined.plan:
            matches=self.joined.match_cells(self.manager.repo.runs(limit=-1),
                        lambda r:(r['scheduled_at'][:10],' 至 '.join(dict.fromkeys(r['dates'])),r['plan']['name'],
                                 KINDS[r['plan']['type']],STATES[r['state']],r['message'].split('\n')[0]),lambda r:r['id'])
            self.offset=min(self.offset,max(0,(len(matches)-1)//50*50))
            self.run_rows=matches[self.offset:self.offset+50]
        else:
            self.joined.accept(None)
            self.run_rows = self.manager.repo.runs(offset=self.offset)
        self.plan_panel.refresh()
        existing = self.manager.selected_run
        self.runs.blockSignals(True)
        self.runs.setCurrentCell(-1,-1)
        fill(self.runs, [[r['scheduled_at'][:16].replace('T', ' '), ' 至 '.join(dict.fromkeys(r['dates'])),
                          r['plan']['name'], KINDS[r['plan']['type']], STATES[r['state']], r['message'].split('\n')[0]]
                         for r in self.run_rows])
        self.runs.blockSignals(False)
        for i, r in enumerate(self.run_rows):
            if r['id'] == existing:
                self.runs.selectRow(i)
                break
        self.select()
        if self.tabs.currentIndex()==2:self.guard(self.refresh_collections)

    def refresh_collections(self):
        from joined_schedule import collections
        b=self.collect_filter
        if self.collect_loading==b.session.serial:
            # Coalesce lifecycle notifications, including the final READY.
            self.collect_again=True
            return
        if b.session.error and not b.session.pending:return
        host=self.manager.host
        claimed=host.stockout_hub.message if getattr(host.stockout_hub,'scheduled_claim',None) else ''
        args=(self.manager.root,host.scheduled.repo,self.manager.repo,claimed,b.plan)
        self.collect_loader.stop()
        self.collect_loading=b.session.serial
        self.collect_again=False
        if b.plan or getattr(host.scheduled,'worker',None):
            self.collect_loader.submit(lambda cancel:read_collections(collections,args,cancel))
        else:
            try:self.collections_loaded(collections(*args),'')
            except Exception as exc:
                from sqlite_write import is_busy
                if not is_busy(exc):
                    self.collections_loaded(None,str(exc))
                    return
                self.note.setText('本地资料正在保存，稍后自动更新运行记录。')
                self.collect_loader.submit(lambda cancel:read_collections(collections,args,cancel))

    def collections_loaded(self,value,error):
        self.collect_loading=None
        retry=self.collect_again
        self.collect_again=False
        if error and retry:
            # A new notification arrived during this read.
            self.refresh_collections()
            return
        if error:
            self.collect_filter.fail(error)
            self.note.setText('未更新运行记录，原列表保留，请重试。'+str(error))
            return
        rows,result=value
        self.collect_filter.accept(result)
        if self.note.text()=='本地资料正在保存，稍后自动更新运行记录。':
            self.note.setText('已更新运行记录。')
        self.collection_data=rows
        self.show_collection_page()
        if retry:self.refresh_collections()

    def search_collections(self):
        self.collection_offset=0
        self.refresh_collections()

    def collection_turn(self,delta):
        if self.collect_filter.session.pending or self.collect_filter.session.error:
            self.note.setText('请等待查询完成或重试。')
            return
        self.collection_offset+=delta
        self.show_collection_page()

    def show_collection_page(self):
        count=len(self.collection_data)
        size=100 if self.collect_filter.plan else max(1,count)
        self.collection_offset=min(max(0,self.collection_offset),max(0,(count-1)//size*size))
        first=self.collection_offset
        self.collection_page.setText(f'共 {count} 条 · 当前 {first+1 if count else 0}–{min(first+size,count)}')
        self.collection_prev.setEnabled(first>0)
        self.collection_next.setEnabled(first+size<count)
        current=self.collect_runs.currentRow()
        previous=self.collect_rows[current] if 0<=current<len(self.collect_rows) else None
        rows=self.collection_data[first:first+size]
        if self.collect_rows==rows:return
        self.collect_rows=rows
        self.collect_runs.setCurrentCell(-1,-1)
        fill(self.collect_runs,[list(row[:5]) for row in rows])
        if previous:
            for i,row in enumerate(rows):
                if (row[0],row[4])==(previous[0],previous[4]):
                    self.collect_runs.selectRow(i)
                    break

    def collection_row(self):
        if self.collect_filter.session.pending or self.collect_filter.session.error:
            raise ValueError('记录未更新，请等待查询完成或重试。')
        idx=self.collect_runs.currentRow()
        if not 0<=idx<len(getattr(self,'collect_rows',[])):raise ValueError('请先选择一条采集或补货运行')
        return self.collect_rows[idx]

    def open_collection(self):
        kind,_,_,_,rid,_=self.collection_row()
        if kind=='补货':
            schedule=self.manager.host.scheduled;schedule.open_history()
            if schedule.dialog:schedule.dialog.select_run(rid)
        elif kind=='报表':
            if self.joined.session.draft is not None:
                self.note.setText('请先处理报表页的筛选草稿，再定位原运行。')
                return
            self.manager.selected_run=rid
            if self.joined.plan:
                self.joined.clear()
            self.offset=next((i//50*50 for i,r in enumerate(self.manager.repo.runs(limit=-1)) if r['id']==rid),0)
            self.tabs.setCurrentIndex(0)
            self.refresh()
            if self.runs.currentRow()<0:
                self.note.setText('未找到对应的报表原运行，请刷新后核对。')
        elif kind=='补货登记':
            self.note.setText('已登记原时点，业务库可写后自动建立原运行')
        else:
            self.manager.host.stockout_hub.selected_run=rid;self.manager.original_stockout()

    def control_collection(self,pause):
        kind,_,_,_,rid,row=self.collection_row()
        host=self.manager.host;self.note.setText('正在核对原运行')
        if not host.scheduled.owner or getattr(host,'readonly',False):raise ValueError('请在持有执行权的窗口继续原运行')
        if kind=='补货':
            if pause:host.scheduled.pause(rid)
            else:host.scheduled.repo.resume(rid,row['revision']);host.scheduled.poll()
        elif kind=='缺货定时':
            from stockout_schedule_queue import Queue
            from stockout_hub_service import preview
            entry=host.stockout_hub;claim=getattr(entry,'scheduled_claim',None)
            if pause and claim and claim['id']==rid and entry.worker:
                if not entry.manual_pause():raise ValueError(entry.message)
                self.note.setText('已请求暂停，原采集任务保留')
            else:
                values=row['request'] or {};plan=None
                if not pause and values.get('input_error'):plan=preview(self.manager.root,values['mode'],values['warehouses'])
                Queue(self.manager.root).request(rid,pause,prepared=plan)
                host.scheduled.poll()
        elif kind=='报表':
            if pause:self.manager.pause(rid)
            else:self.manager.repo.request(rid);host.scheduled.poll()
        else:
            self.open_collection()
            self.note.setText('已定位原缺货采集，请在原工作页处理')
        self.refresh_collections()

    def run(self):
        i = self.runs.currentRow()
        if i < 0 or i >= len(self.run_rows):
            raise ValueError('请先选择一行运行记录')
        item = self.run_rows[i]
        return self.manager.repo.inspect(item['id'])

    def set_run_actions(self, run=None, artifact=None):
        context = run or {}
        state = context.get('state')
        checks = {'查看缺项': bool(run), '补日报资料': context.get('plan', {}).get('type') == 'business_daily',
                  '暂停本次': state in ('QUEUED', 'WAITING'), '继续原运行': state in ('WAITING', 'REVIEW', 'PAUSED'),
                  '按新资料另跑': bool(run) and state != 'RUNNING',
                  '打开成品': bool(artifact and artifact.get('published_at')), '打开目录': bool(artifact)}
        for key, control in self.run_actions.items():
            control.setEnabled(checks[key])
        self.run_actions['继续原运行'].setToolTip('沿用原运行号、业务日期和计划范围；可按缺项补资料后继续。')

    def select(self):
        if self.runs.currentRow() >= 0:
            self.guard(self.show_missing)
        else:
            self.detail.clear()
            self.set_run_actions()

    def show_missing(self):
        run, artifact = self.run()
        self.manager.selected_run = run['id']
        self.set_run_actions(run, artifact)
        dates = ' 至 '.join(dict.fromkeys(run['dates']))
        parts = [run['message'], f"原计划 {run['plan']['name']} · 业务日 {dates}",
                 '最晚等到 ' + run['deadline'][:16].replace('T', ' '), '运行号 ' + run['id']]
        if artifact:
            parts.extend([artifact['path'], 'SHA-256 ' + artifact['sha256']])
        self.detail.setPlainText('\n'.join(parts))

    def supply(self):
        try:
            run, _ = self.run()
        except ValueError:
            run = None
        if run and run['plan']['type'] != 'business_daily':
            raise ValueError('该运行使用缺货采集快照或原仓单。请在原工作页补齐后继续。')
        day = run['dates'][1] if run else today()
        dialog = Materials(self, self.manager.root, day)
        dialog.exec()
        self.manager.poll()
        self.refresh()

    def pause(self):
        self.manager.pause(self.run()[0]['id'])
        self.refresh()

    def resume(self):
        self.manager.repo.request(self.run()[0]['id'])
        self.manager.poll()
        self.refresh()

    def repeat(self):
        run, _ = self.run()
        plan = {**run['plan'], 'date_rule': 'fixed', 'dates': run['dates']}
        self.manager.selected_run = self.manager.repo.manual(plan, uuid.uuid4().hex, repeated_from=run['id'])['id']
        self.manager.poll()
        self.refresh()

    def open_file(self):
        run, artifact = self.run()
        if not artifact or not artifact.get('published_at'):
            raise ValueError('成品回执尚未完成')
        from export_files import sha256
        path = Path(artifact['path'])
        if not path.exists() or sha256(path) != artifact['sha256']:
            raise ValueError('成品已移动或内容发生变化：' + str(path))
        _open(path)

    def open_folder(self):
        run, artifact = self.run()
        _open(Path(artifact['path']).parent if artifact else run['plan']['directory'])

    def search_runs(self):
        self.offset=0
        self.refresh()

    def turn(self, delta):
        self.offset = max(0, self.offset + delta)
        self.refresh()


class Materials(QDialog):
    def __init__(self, parent, root, day):
        super().__init__(parent)
        self.root, self.day = root, day
        self.setWindowTitle('经营日报资料 · ' + day)
        self.resize(950, 475)
        layout = QVBoxLayout(self)
        guidance = label('业务日 ' + day + '。自动读取已采用的门店规则和本业务日快照。补充的规则表可沿用到后续日期。')
        guidance.setWordWrap(True)
        layout.addWidget(guidance)
        form = QFormLayout()
        layout.addLayout(form)
        self.files, self.actions, self.reusable = {}, {}, set()
        for key, title in sources.SUPPLEMENTS.items():
            row = QHBoxLayout()
            name = self.files[key] = label('', 'muted')
            name.setWordWrap(True)
            row.addWidget(name, 1)
            action = self.actions[key] = button('选择当日原件', lambda checked=False, role=key:self.choose(role))
            row.addWidget(action)
            form.addRow(title, row)
        self.coverage = label('', 'muted')
        self.coverage.setWordWrap(True)
        layout.addWidget(self.coverage)
        layout.addStretch()
        actions = QHBoxLayout()
        actions.addWidget(button('登记历史资料清单', lambda:self.choose(None)))
        actions.addStretch()
        actions.addWidget(button('完成', self.accept, True))
        layout.addLayout(actions)
        self.refresh()

    def refresh(self):
        try:
            profile = sources.profile(self.root, self.day)
            refs = sources.supplement_refs(self.root, profile)
            rules = sources.store_rules(self.root, self.day)
            self.reusable = set(sources.RULE_FILES) if self.day == today() else set()
            if not rules:
                self.reusable.discard('stores')
            for key, label_widget in self.files.items():
                ref = refs.get(key)
                note = '需登记该日必卖清单·剔除大仓缺货率' if key == 'must_sell' else '待登记规则原件'
                if ref:
                    date_note = f' · {ref["effective_day"]} 起采用' if ref.get('effective_day') else ' · 当日原件'
                    note = f'{ref["name"]} · {ref["sha256"][:12]}' + date_note
                elif key == 'weeks' and (defaults := sources.template_weeks(self.day)):
                    note = f'{defaults["month"]} 目标已采用 · {defaults["source"]["name"]}\n可补已发布周实际'
                if key == 'stores' and (not ref or ref.get('effective_day')):
                    if rules:
                        if ref:
                            try:
                                sources.resolved_roster(self.root, ref, rules)
                            except (ValueError, OSError) as exc:
                                note += '\n' + str(exc)
                        note = (f'已引用门店 {len(rules["stores"])} 家、主从仓 {len(rules["routes"])} 家'
                                f' · {rules["version"][:12]}\n'
                                + (note if ref else '待补门店标签和运营负责人'))
                    else:
                        note = '未找到该日采用的门店范围和主从仓，需登记当日完整清单'
                label_widget.setText(note)
                self.actions[key].setText('采用标签与负责人' if key == 'stores' and key in self.reusable else
                                          '采用规则原件' if key in self.reusable else '选择当日原件')
            catalogs = sources.catalog_refs(self.root, self.day, profile)
            lines = []
            for warehouse, ref in catalogs.items():
                if not ref:
                    lines.append(warehouse + ' · 所选业务日无可采用的库存快照')
                    continue
                source = ref.get('file', ref)
                kind = '已登记' if 'file' in ref else '已核验的仓资料同步' if 'adopted' in ref else '缺货率已发布快照'
                proof = '' if source.get('account') else ' · 仓账号待核'
                lines.append(f'{warehouse} · {kind} · {source["observed"]} · '
                             f'{(source.get("sha256") or source["source_sha"])[:12]}{proof}')
            if profile['sales']:
                lines.append(f'已登记门店建议原件 {len(profile["sales"])} 份')
            else:
                stores = {s['code'] for s in rules['stores']} if rules and (not refs.get('stores') or refs['stores'].get('effective_day')) else None
                count = len(sources.native_stores(self.root, self.day, stores))
                lines.append(f'采用该日已发布门店建议 {count} 家' if count else '所选业务日暂无已发布门店建议')
            self.coverage.setText('\n'.join(lines))
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.coverage.setText('暂不能核对日报资料 · ' + str(exc))

    def choose(self, key):
        formats = '日报资料清单 (*.json)' if key is None else '表格 (*.xlsx);;周值 (*.json)' if key == 'weeks' else '表格 (*.xlsx)'
        selected, _ = QFileDialog.getOpenFileName(self, '登记该业务日资料', '', formats)
        if not selected:
            return
        try:
            if key is None:
                sources.import_profile(self.root, self.day, selected)
            else:
                sources.register_supplement(self.root, self.day, key, selected, as_rule=key in self.reusable)
            self.refresh()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, '资料未登记', str(exc))


def read_collections(read,args,cancel):
    # Only retry the read, never dispatch the business command again.
    from sqlite_write import is_busy
    from runtime_support import checkpoint
    from time import monotonic
    deadline=monotonic()+8
    for delay in (.12,.3,.65,1.,1.5,None):
        checkpoint(cancel)
        try:
            return read(*args,cancel)
        except Exception as exc:
            if not is_busy(exc) or delay is None or monotonic()>=deadline:
                raise
            cancel.wait(delay)
