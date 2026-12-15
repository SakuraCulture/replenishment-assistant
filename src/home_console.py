"""Supply plan console for the existing application window."""
from functools import partial
from time import monotonic

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QPushButton, QScrollArea, QVBoxLayout, QWidget

from aoxiang_ui_common import Call
from console_layout import ResponsiveGrid
from home_console_data import clock, local_time, plan_row, read_sections, signed_value, timed_plans
from ui_controls import button, label
import work_repository as wr


def amount(value):
    return f'¥{value:,.2f}' if value is not None else '待更新'


def time_text(value, pattern='%m-%d %H:%M'):
    return value.strftime(pattern) if value else '时间未留存'


def panel(name):
    frame = QFrame()
    frame.setObjectName('consolePanel')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(7)
    layout.addWidget(label(name, 'consoleHeading'))
    return frame, layout


class Listing(QWidget):
    def __init__(self, title, open_row, *, limit=3, empty='暂无记录', more_in_header=False):
        super().__init__()
        self.title = title
        self.open_row = open_row
        self.limit = limit
        self.rows = None
        self.more_button = None
        if more_in_header:
            self.more_button = button('查看全部', self.show_all)
            self.more_button.setObjectName('consoleRowButton')
        self.layout_rows = QVBoxLayout(self)
        self.layout_rows.setContentsMargins(0, 0, 0, 0)
        self.layout_rows.setSpacing(4)
        self.render([], empty)

    def add(self, layout, row, *, detail=False):
        text = f"{time_text(row['at'])}  ·  {row['state']}" if row['at'] else row['state']
        if row['scope']:
            text += '  ·  ' + row['scope']
        item = QWidget()
        line = QHBoxLayout(item)
        line.setContentsMargins(0, 1, 0, 1)
        column = QVBoxLayout()
        column.setSpacing(1)
        column.addWidget(label(row['title'], 'consoleRowTitle'))
        column.addWidget(label(text, 'consoleNote'))
        if detail and row['note']:
            column.addWidget(label(row['note'], 'consoleNote'))
        line.addLayout(column, 1)
        action = button('查看', partial(self.open_row, row))
        action.setAccessibleName('查看' + row['title'])
        action.setObjectName('consoleRowButton')
        action.setToolTip(row['note'] or row['title'])
        line.addWidget(action, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(item)
        if row['note']:
            column.itemAt(0).widget().setToolTip(row['note'])

    def render(self, rows, empty):
        if (rows, empty) == self.rows:
            return
        self.rows = (rows, empty)
        while self.layout_rows.count():
            old = self.layout_rows.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        if not rows:
            self.layout_rows.addWidget(label(empty, 'consoleNote'))
        for row in rows[:self.limit]:
            self.add(self.layout_rows, row)
        if self.more_button is not None:
            self.more_button.setText(f'查看全部（{len(rows)}）')
            self.more_button.setVisible(len(rows) > self.limit)
        elif len(rows) > self.limit:
            more = button(f'查看全部（{len(rows)}）', self.show_all)
            more.setObjectName('consoleRowButton')
            self.layout_rows.addWidget(more, alignment=Qt.AlignmentFlag.AlignRight)

    def show_all(self):
        dialog = QDialog(self.window())
        dialog.setWindowTitle(self.title)
        dialog.resize(670, 495)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        layout.addWidget(scroll, 1)
        content = QWidget()
        all_rows = QVBoxLayout(content)
        scroll.setWidget(content)
        for row in self.rows[0]:
            self.add(all_rows, row, detail=True)
        all_rows.addStretch()
        layout.addWidget(button('关闭', dialog.accept))
        dialog.exec()
        dialog.deleteLater()


class Console(QScrollArea):
    def __init__(self, host, tasks):
        super().__init__(host)
        self.host, self.tasks = host, tasks
        self.metadata, self.errors, self.monitor_snapshots = {}, {}, {}
        self.summary_reader = self.value_reader = None
        self.value_key = self.requested_value_key = None
        self.value_result = None
        self.meta_updated = None
        self.last_value_change = None
        self._retire = False
        self.metadata_reread = False
        self.setObjectName('supplyPlanConsole')
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName('supplyPlanContents')
        self.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(16, 10, 16, 14)
        layout.setSpacing(10)

        self.dates = label('', 'consoleNote')
        title = QWidget()
        heading = QVBoxLayout(title)
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(1)
        heading.addWidget(label('供应链计划总览', 'consoleTitle'))
        heading.addWidget(self.dates)
        self.refresh_btn = button('刷新首页数据', self.refresh)
        self.refresh_btn.setAccessibleName('刷新首页数据和待办')
        self.resume_btn = button('继续已保存草稿', host.resume_today)
        self.start_btn = button('开始日常补货', self.open_daily, True)
        from production_readiness_ui import open_readiness
        self.readiness_btn = button('生产就绪检查', lambda: open_readiness(host))
        actions = ResponsiveGrid([self.readiness_btn, self.refresh_btn, self.resume_btn, self.start_btn], 4, 114)
        layout.addWidget(ResponsiveGrid([title, actions], 2, 354, spacing=15))

        from business_decision_ui import Board
        self.decisions = Board(host, self.refresh)
        self.decisions.joined.anchor = self
        layout.addWidget(self.decisions)
        tasks.setParent(self)
        tasks.hide()

        self.kpis = {}
        for key, title in (('signed', '今日已签发订单'), ('stores', '今日已签发门店'), ('amount', '今日签发货值'),
                           ('unfinished', '未完成订单'), ('stockout', '最新门店缺货率'), ('attention', '异常待核仓单')):
            card, box = panel(title)
            box.itemAt(0).widget().setObjectName('consoleCardCaption')
            number, scope = label('待更新', 'consoleNumber'), label('', 'consoleNote')
            box.addWidget(number)
            box.addWidget(scope)
            self.kpis[key] = card, number, scope
        layout.addWidget(ResponsiveGrid([x[0] for x in self.kpis.values()], 6, 145))

        timelines, timelines_layout = panel('计划执行日程')
        self.plans = Listing('计划执行日程', self.open_row, empty='正在读取已保存日程…')
        timelines_layout.addWidget(self.plans)
        timelines_layout.addStretch()
        ops, ops_layout = panel('经营监控')
        self.monitor = {}
        for key, title in (('stockout', '门店缺货治理'), ('inventory', '库存资金治理'), ('fulfilment', '补货履行监控')):
            row = QHBoxLayout()
            text = QVBoxLayout()
            text.setSpacing(1)
            text.addWidget(label(title, 'consoleRowTitle'))
            self.monitor[key] = label('待更新', 'consoleNote')
            text.addWidget(self.monitor[key])
            if key == 'fulfilment':
                self.fulfilment_metric = QComboBox()
                for mode, name in (('skus', 'SKU 款次'), ('quantity', '数量'), ('value', '货值')):
                    self.fulfilment_metric.addItem(name, mode)
                self.fulfilment_metric.setAccessibleName('补货履行统计口径')
                self.fulfilment_metric.currentIndexChanged.connect(self.show_monitors)
            row.addLayout(text, 1)
            if key == 'fulfilment':
                row.addWidget(self.fulfilment_metric)
            action = button('查看', partial(self.open_monitor, key))
            action.setObjectName('consoleRowButton')
            action.setAccessibleName('查看' + title)
            row.addWidget(action)
            ops_layout.addLayout(row)
        ops_layout.addStretch()
        layout.addWidget(ResponsiveGrid([timelines, ops], 2, 365))

        exceptions, exceptions_layout = panel('异常中心')
        self.exceptions = Listing('异常中心', self.open_row, limit=3, empty='正在读取已有待核事项…')
        exceptions_layout.addWidget(self.exceptions)
        exceptions_layout.addStretch()
        jobs, jobs_layout = panel('后台作业中心')
        self.active = label('正在读取作业状态…', 'consoleRowTitle')
        self.jobs = Listing('后台作业记录', self.open_row, limit=2, empty='暂无近期作业记录', more_in_header=True)
        if getattr(host,'production_tasks',None):
            self.jobs.more_button.clicked.disconnect()
            self.jobs.more_button.clicked.connect(self.show_jobs)
        refresh_jobs = QPushButton('重新检查后台')
        refresh_jobs.setObjectName('consoleRowButton')
        refresh_jobs.setAutoDefault(False)
        refresh_jobs.clicked.connect(host.aoxiang_workflows.retry_queue)

        title = jobs_layout.takeAt(0).widget()
        header = QGridLayout()
        header.setHorizontalSpacing(12)
        header.setVerticalSpacing(4)
        header.setColumnStretch(0, 1)
        header.addWidget(title, 0, 0)
        header.addWidget(self.jobs.more_button, 0, 1)
        header.addWidget(self.active, 1, 0)
        header.addWidget(refresh_jobs, 1, 1)
        jobs_layout.addLayout(header)
        jobs_layout.addWidget(self.jobs)

        divider = QFrame()
        divider.setObjectName('consoleJobDivider')
        divider.setFixedHeight(1)
        jobs_layout.addWidget(divider)
        runner = host.jst_fulfillment_runner
        self.payment_btn = button('核对回读付款资料', runner.open_review)
        self.job_actions = ResponsiveGrid([
            button('查看翱象批次作业', host.aoxiang_workflows.open_queue),
            button('全部有效采购单同步', self.open_receipts),
            self.payment_btn, button('数据维护', self.open_maintenance)], 2, 158)
        jobs_layout.addWidget(self.job_actions)
        jobs_layout.addStretch()
        layout.addWidget(ResponsiveGrid([exceptions, jobs], 2, 365))
        layout.addStretch()
        tasks.changed.connect(self.task_data_changed)
        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(1200)
        self.ui_timer.timeout.connect(self.tick)
        self.ui_timer.start()
        runner.changed.connect(self.refresh_live)
        host.aoxiang_workflows.changed.connect(self.refresh_live)
        host.production_tasks.decisions_changed.connect(self.refresh_decisions)
        if runner:=getattr(host,'jst_fulfillment_runner',None):
            runner.changed.connect(self.refresh_decisions)
        self.render_kpis()

    def open_daily(self):
        host = self.host
        host.show_section(1)
        if host.worker:
            return
        if not host.input_dirty and any(s['state'] == '已完成' for s in host.states.values()):
            host.navigate(3)
        else:
            host.navigate(0)

    def entered(self):
        self.tasks.refresh_if_due()
        if self.meta_updated is None or monotonic() - self.meta_updated >= 30:
            self.read_metadata()
        self.read_value()
        self.refresh_live()

    def tick(self):
        if self.host.closing:
            return
        self.update_footer()
        self.refresh_decisions()
        if self.isVisible() or getattr(getattr(self.host,'production_tasks',None),'window',None) and self.host.production_tasks.window.isVisible():
            if self.meta_updated is None or monotonic() - self.meta_updated >= 30:
                self.read_metadata()
            if self.isVisible():
                self.read_value()
            self.refresh_live()

    def refresh(self):
        self.tasks.refresh()
        self.read_metadata()
        self.refresh_live()

    def read_metadata(self):
        if self._retire or self.host.closing:
            return
        if self.summary_reader:
            self.metadata_reread = True
            return
        host = self.host
        folder, path, ax_path = host.repository.folder, host.work_repository.path, host.aoxiang_workflows.store.path
        task = Call(lambda _: read_sections(path, folder, ax_path), self)
        self.summary_reader = task
        task.succeeded.connect(self.metadata_ready)
        task.failed.connect(self.metadata_failed)
        task.finished.connect(self.metadata_finished)
        task.start()
        self.update_refresh_button()

    def metadata_ready(self, result):
        values, self.errors = result
        # Keep a stale, already-running local read from offering a second authorization.
        if 'platform' in values:
            pending = getattr(self.host.aoxiang_workflows, 'authorized_previews', {})
            for job in values['platform'][1]:
                pending.pop(job['id'],None)
        self.metadata.update(values)
        self.refresh_live()

    def metadata_failed(self, message):
        self.errors['overview'] = message

    def metadata_finished(self):
        self.meta_updated = monotonic()
        self.summary_reader.deleteLater()
        self.summary_reader = None
        self.refresh_live()
        if self.metadata_reread:
            self.metadata_reread = False
            self.read_metadata()

    def task_data_changed(self):
        self.read_value()
        self.refresh_live()

    def refresh_decisions(self):
        if self._retire or self.host.closing or not hasattr(self.host, 'fulfillment'):
            return
        from business_decision_ui import project
        self.decisions.set_decisions(project(self), ready=self.tasks.data is not None and 'platform' in self.metadata)

    def read_value(self):
        day = wr.today()
        if not self.tasks.data or self._retire or self.host.closing:
            return
        key = day, self.tasks.updated
        if self.value_reader or key == self.requested_value_key:
            return
        heads = self.tasks.data['signed'].get(day, [])
        self.requested_value_key = key
        if not heads:
            self.value_key, self.value_result = key, (0, 0)
            return
        path = self.host.work_repository.path
        task = Call(lambda _: signed_value(path, heads), self)
        self.value_reader = task
        task.succeeded.connect(lambda result: self.value_ready(key, result))
        task.failed.connect(lambda message: self.value_ready(key, (None, len(heads)), message))
        task.finished.connect(self.value_finished)
        task.start()

    def value_ready(self, key, result, error=None):
        self.value_key, self.value_result = key, result
        self.last_value_change = error
        self.render_kpis()

    def value_finished(self):
        self.value_reader.deleteLater()
        self.value_reader = None
        self.read_value()
        self.render_kpis()

    def set_kpi(self, key, value, scope, tip=''):
        card, num, note = self.kpis[key]
        num.setText(value)
        note.setText(scope)
        card.setToolTip(tip or scope)
        unknown = value in ('待更新', '未采集', '待核', '暂无数据')
        if num.property('unknown') != unknown:
            num.setProperty('unknown', unknown)
            num.style().unpolish(num)
            num.style().polish(num)

    def render_kpis(self):
        day = wr.today()
        updated = time_text(self.tasks.updated, '%m-%d %H:%M:%S') if self.tasks.updated else '待读取'
        self.dates.setText(f'当前日期 {wr.today()}  ·  业务日期 {self.host.job_day}  ·  订单刷新 {updated}')
        data = self.tasks.data
        heads = data['signed'].get(day, []) if data else []
        source = day + ' · 日常补货'
        self.set_kpi('signed', f'{len(heads):,} 单' if data else '待更新', source)
        self.set_kpi('stores', f"{len({h['store'] for h in heads}):,} 店" if data else '待更新', source)
        total, missing = self.value_result if self.value_key == (day, self.tasks.updated) else (None, 0)
        signed_scope = source + (f' · {missing} 单货值待核' if missing else '')
        signed_text = amount(total)
        if missing and total is not None:
            signed_text += '（部分）'
        self.set_kpi('amount', signed_text, signed_scope,
                     self.last_value_change or '当前有效签发仓单冻结金额。旧归档缺少分仓货值时保留待核。')
        self.set_kpi('unfinished', f"{len(data['unfinished']):,} 单" if data else '待更新', '全部有效业务日期')
        self.set_kpi('attention', f"{len(data['groups']['attention']):,} 单" if data else '待更新',
                     '订单跟踪 · 异常待核', '与订单跟踪的异常待核范围一致。异常中心也显示其他来源的记录。')
        snapshot = self.metadata.get('stockout')
        if snapshot:
            rate = snapshot['total']['rate']
            value = f'{rate:.1%}' if rate is not None else '待核'
            source = f"{snapshot['day']} · {snapshot['complete']}/{snapshot['selected']} 店"
            if 'stockout' in self.errors:
                source += ' · 上次结果'
            self.set_kpi('stockout', value, source, f"经营默认口径 · 已剔除考核、停采及仓禁用 · 发布于 {snapshot['published']} · {snapshot['total']['status']}")
        else:
            self.set_kpi('stockout', '待更新' if 'stockout' not in self.metadata or 'stockout' in self.errors else '未采集',
                         '最近已发布门店日报', self.errors.get('stockout', ''))

    def save_monitor(self, key, snapshot):
        if key == 'inventory' and snapshot is not None:
            self.monitor_snapshots.setdefault(key, {})[snapshot['view']] = snapshot
        elif snapshot is None:
            self.monitor_snapshots.pop(key, None)
        else:
            self.monitor_snapshots[key] = snapshot
        self.show_monitors()

    def clear_monitors(self):
        self.monitor_snapshots.clear()
        self.show_monitors()

    def show_monitors(self):
        snapshot = self.metadata.get('stockout')
        if snapshot:
            value = snapshot['total']['rate']
            mandatory = snapshot['mandatory']['rate']
            text = f"{snapshot['day']} · {snapshot['complete']}/{snapshot['selected']} 店"
            text += f' · 必采 {mandatory:.1%}' if mandatory is not None else ' · 必采待核'
            previous = snapshot['previous']
            if previous and previous['rate'] is not None and value is not None:
                text += f" · 较 {snapshot['previous_day'][5:]} {100 * (value - previous['rate']):+.1f} 个百分点"
            if 'stockout' in self.errors:
                text += ' · 上次结果'
            self.monitor['stockout'].setText(text)
            self.monitor['stockout'].setToolTip('两期按各自已发布覆盖范围比较。' + self.errors.get('stockout', ''))
        else:
            self.monitor['stockout'].setText('日报未采集' if 'stockout' in self.metadata else '日报待更新')
            self.monitor['stockout'].setToolTip(self.errors.get('stockout', ''))
        inventory = self.monitor_snapshots.get('inventory', {})
        values = [inventory.get(view) for view in ('stock', 'inbound', 'position')]
        primary = max((v for v in values if v), key=lambda v: v['at'], default=None)
        if primary:
            texts = []
            for name, record in zip(('现货', '在途', '总持有'), values):
                if not record or record['scope_key'] != primary['scope_key']:
                    continue
                value = record['value']
                texts.append(name + ' ' + (amount(value) if value is not None else '待核') +
                             ('（已计价）' if record['partial'] and value is not None else ''))
            self.monitor['inventory'].setText(' · '.join(texts) + '\n' + primary['scope'])
            self.monitor['inventory'].setToolTip('最近一次正式货盘查询 · ' + time_text(primary['at'], '%m-%d %H:%M:%S'))
        else:
            self.monitor['inventory'].setText('待查询正式货盘')
        fulfilment = self.monitor_snapshots.get('fulfilment')
        if fulfilment:
            mode = self.fulfilment_metric.currentData()
            values = fulfilment['values'][mode]
            names = ('建议', '签发', '店回传', '运营回传', '下单', '收货')
            self.monitor['fulfilment'].setText(fulfilment['scope'] + '\n' +
                                              ' → '.join(f'{name} {v}' for name, v in zip(names, values)))
            self.monitor['fulfilment'].setToolTip('沿用经营分析六个阶段 · 查询于 ' + time_text(fulfilment['at']))
        else:
            self.monitor['fulfilment'].setText('待查询订单经营分析')

    def open_monitor(self, key):
        if key == 'stockout':
            self.host.stockout_hub.enter_kind('store')
        elif key == 'inventory':
            self.host.show_section(3)
            self.host.tracking_tabs.setCurrentIndex(2)
        else:
            self.host.navigation.buttons['analytics'].click()

    def update_refresh_button(self):
        busy = self.tasks.busy or self.summary_reader is not None
        self.refresh_btn.setEnabled(not busy)
        self.refresh_btn.setText('正在刷新…' if busy else '刷新首页数据')

    def open_maintenance(self):
        from data_maintenance_ui import hub
        hub(self.host)

    def open_receipts(self):
        from aoxiang_workflow_ui import open_receipt_selection
        open_receipt_selection(self.host, self.host)

    def open_row(self, row):
        target, key = row['target'], row['key']
        host = self.host
        if target == 'ax':
            host.aoxiang_workflows.open_queue(key)
        elif target == 'ax_fetch':
            from aoxiang_fetch_ui import open_fetch
            open_fetch(host,original=key)
        elif target == 'timed':
            host.timed_workbench.open_schedules()
        elif target in ('timed_runs', 'report_runs'):
            if target == 'report_runs':
                host.timed_workbench.selected_run = key
                host.timed_workbench.open().tabs.setCurrentIndex(0)
            elif key:
                host.scheduled.open_history()
                if host.scheduled.dialog:
                    host.scheduled.dialog.select_run(key)
            else:
                host.timed_workbench.open().tabs.setCurrentIndex(2)
        elif target == 'stockout':
            if key:
                host.stockout_hub.selected_run = key
            host.stockout_hub.enter_kind('store')
        elif target in ('policy', 'opening'):
            from special_ui import open_desk
            page = open_desk(host, target)
            if key:
                page.select_policy(key)
        elif target == 'receipt':
            host.jst_fulfillment_runner.open_review()
        elif target == 'jst_followup':
            from business_scenes import open_tracking
            open_tracking(host)
        elif target == 'receipts':
            self.open_receipts()
        elif target == 'batch':
            self.tasks.open_batch()
        elif target == 'attention':
            self.tasks.open_group('attention')
        elif target == 'connections':
            host.browser_startup.open_details()
        elif target == 'daily':
            host.show_section(1)

    def running(self):
        h = self.host
        rows = []
        if h.worker:
            done = sum(x.get('state') in ('已完成', '计算失败') for x in h.states.values())
            rows.append(('手动补货', f'{done}/{len(h.states)} 家门店已处理' if h.states else ''))
        if h.scheduled.worker or h.scheduled.publisher:
            active = next((item for item in h.scheduled.recent if item['id'] == h.scheduled.running_id), {})
            rows.append(('定时补货', active.get('message') or '执行中'))
        if h.timed_workbench.worker:
            rows.append(('定时报表', '执行中'))
        if h.aoxiang_workflows.worker:
            rows.append(('翱象批次', h.aoxiang_workflows.message))
        if h.jst_fulfillment_runner.worker:
            rows.append(('聚水潭原单付款回查', h.jst_fulfillment_runner.message))
        if h.jst_generator.worker:
            rows.append(('聚水潭下单／分配', '执行中'))
        for entry in (h.stockout_hub, h.stockout, h.warehouse_stockout):
            if entry.worker and (entry.background or entry.worker.operation in ('collect', 'hub_collect', 'hub_scheduled', 'rerun', 'recalculate')):
                rows.append(('缺货率采集', entry.message))
        return rows

    def update_footer(self):
        indicator = getattr(self.host, 'browser_status', None)
        if not indicator:
            return
        rows = self.running()
        ax_jobs = self.metadata.get('ax', ([], [], []))[1]
        queued = any(row['status'] in ('QUEUED', 'YIELDED') for row in ax_jobs)
        queued = queued or self.host.scheduled.queued_for_execution or self.host.stockout_hub.queued
        center = getattr(self.host, 'production_tasks', None)
        if center:
            rows = [row for row in rows if row[0] != '手动补货']
            rows.extend(item for item in center.items if item.state == 'RUNNING')
            queued = queued or any(item.state in ('QUEUED','WAITING') for item in center.items)
        indicator.set_background(len(rows), bool(queued), self.metadata.get('ax') is not None and 'ax' not in self.errors,
                                 self.host.aoxiang_workflows.queue_error)

    def show_jobs(self):
        center = getattr(self.host, 'production_tasks', None)
        if center:
            center.open()
            return
        if self.host.sections.currentIndex() != 0:
            self.host.show_section(0)
        self.ensureWidgetVisible(self.active, 10, 35)

    def refresh_live(self):
        if self._retire or not hasattr(self.host, 'scheduled'):
            return
        self.update_refresh_button()
        self.render_kpis()
        self.show_monitors()
        self.update_footer()
        h = self.host
        if h.worker:
            daily_title = '返回本轮补货作业'
        elif not h.input_dirty and any(row['state'] == '已完成' for row in h.states.values()):
            complete = [s for s, row in h.states.items() if row['state'] == '已完成']
            if h.readonly or h.job_day != wr.today():
                daily_title = '查看历史补货结果'
            elif all(h.production.fully_signed(s) for s in complete):
                daily_title = '查看本轮已签发结果'
            else:
                daily_title = '继续审核本轮结果'
        else:
            daily_title = '开始日常补货'
        self.start_btn.setText(daily_title)
        self.start_btn.setAccessibleName(daily_title)
        current = self.running()
        ax_plans, ax_jobs, ax_exceptions = self.metadata.get('ax', ([], [], []))
        runner = h.jst_fulfillment_runner
        plans = timed_plans(h.scheduled.schedules) + self.metadata.get('special', []) + ax_plans
        if runner.next_at:
            at = local_time(runner.next_at / 1000)
            plans.append(plan_row(at, '聚水潭原单付款回查', '现有合资格原单', 'jst_followup',
                                  '执行中' if runner.worker else '等待资源' if runner.waiting else '等待执行'))
        ready = self.meta_updated is not None or bool(self.metadata)
        plan_note = '部分日程读取待更新' if self.errors.keys() & {'overview', 'special', 'ax'} else '暂无已登记的执行日程'
        self.plans.render(sorted(plans, key=lambda row: row['at']) if plans else [],
                          plan_note if ready else '正在读取已保存日程…')

        scheduled = []
        from scheduled_replenishment import STATES
        for run in h.scheduled.recent[:18]:
            status = run['state']
            complete = sum(item.get('state') == 'READY' for item in run.get('stores', []))
            row = plan_row(run.get('updated', run.get('at', run.get('created'))), '定时补货', f"{complete}/{len(run.get('stores', []))} 家门店",
                           'timed_runs', STATES.get(status, status), key=run['id'], note=run.get('message', ''))
            scheduled.append({**row, 'status': status})
        history = [*ax_jobs, *scheduled, *self.metadata.get('reports', []), *self.metadata.get('stockout_runs', []),
                   *self.metadata.get('fetch',[])]
        history.sort(key=lambda row: (row['status'] not in ('RUNNING', 'QUEUED', 'WAITING', 'YIELDED'),
                                     -row['at'].timestamp() if row['at'] else 0))
        if hasattr(h, 'production_tasks'):
            h.production_tasks.set_history(history)
        queued = sum(row['status'] in ('QUEUED', 'WAITING', 'YIELDED') for row in history)
        if h.aoxiang_workflows.queue_error:
            text = '翱象队列需处理 · ' + h.aoxiang_workflows.queue_error
        elif current:
            text = '；'.join(' · '.join(filter(None, row)) for row in current)
        elif queued:
            text = f'{queued} 项已排队或等待资源'
        else:
            text = '当前无执行中或排队任务' if ready and not self.errors else '未见本机运行任务 · 作业记录待读取'
        self.active.setText(text)
        self.jobs.render(history, '暂无近期作业记录' if ready else '正在读取原作业记录…')

        exceptions = list(ax_exceptions)
        for row in [*scheduled, *self.metadata.get('reports', []), *self.metadata.get('stockout_runs', [])]:
            if row['status'] in ('FAILED', 'REVIEW', 'PARTIAL', 'MISSED'):
                exceptions.append(row)
        orders = self.tasks.data
        if orders and orders['groups']['attention']:
            rows = orders['groups']['attention']
            title = '原采购关联依据待核' if all(h.get('purchase_history') for h in rows) else '仓单异常待核'
            exceptions.append(plan_row(None, title, f'{len(rows)} 张仓单', 'attention', '待处理'))
        if orders and orders['latest_batch']:
            batch = orders['latest_batch']
            pending = sum(batch['counts'].get(s, 0) for s in ('pending', 'failed'))
            exceptions.append(plan_row(batch.get('created'), '未完成分配批次', f'待处理 {pending} 单',
                                       'batch', '已暂停' if batch['status'] == 'paused' else '可继续',
                                       note=batch.get('label', '')))
        pending = len(runner.pending)
        if pending:
            exceptions.append(plan_row(None, '回读付款资料待确认', f'{pending} 张仓单', 'receipt', '待人工核对'))
        startup = h.browser_startup
        for name, record in startup.records.items():
            if record['state'] in ('WRONG_ACCOUNT', 'FAILED'):
                exceptions.append(plan_row(record.get('checked_at'), '连接或身份核验异常', name, 'connections',
                                           '待处理', note=record.get('message', '')))
        self.payment_btn.setText(f'核对回读付款资料（{pending}）')
        self.payment_btn.setEnabled(bool(pending) and not runner.worker and not runner.stopping)
        self.exceptions.render(exceptions, '暂无已识别的待核事项' if ready and orders is not None and not self.errors
                               else '待核记录待读取')
        self.refresh_decisions()

    def prepare_close(self):
        self._retire = True
        self.ui_timer.stop()
        for task in (self.summary_reader, self.value_reader):
            if task:
                task.wait()
