"""Operator's view of the original per-store calculation queue."""
from collections import Counter
from datetime import datetime
from time import time, monotonic

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QComboBox, QFrame, QLabel, QWidget

from daily_desk import Brief, Indicators, Sections, panel, row
from daily_tables import Cell, Grid, Rows
from scheduled_snapshots import fields_for
from ui_controls import button, label

STATES = ('已完成', '计算中', '排队中', '计算失败', '已停止')
COLORS = ('#2b8276', '#577f9f', '#a0aeb4', '#a64b4b', '#7d727e')
TONES = ('ready', 'active', 'muted', 'blocked', 'muted')


def clock(timestamp):
    return datetime.fromtimestamp(timestamp).strftime('%H:%M:%S') if timestamp else '—'


def elapsed(start, finish, state, current):
    if not start or not finish and state != '计算中':
        return None
    return max(0, int((finish or current)-start))


def duration(seconds):
    if seconds is None:
        return '—'
    minutes, rest = divmod(seconds, 60)
    return f'{minutes} 分 {rest:02} 秒' if minutes else f'{rest} 秒'


class Segments(QFrame):
    def __init__(self):
        super().__init__()
        self.counts = {}
        self.setFixedHeight(12)

    def set_counts(self, counts):
        if self.counts != counts:
            self.counts = counts
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#e2eaeb'))
        total = sum(self.counts.values())
        if total:
            drawn = left = 0
            for state, color in zip(STATES, COLORS):
                drawn += self.counts.get(state, 0)
                right = round(drawn*self.width()/total)
                painter.fillRect(QRect(left, 0, right-left, self.height()), QColor(color))
                left = right


class RunPage:
    def __init__(self, desk):
        self.h = h = desk.host
        _, page = desk.page(h.run_page)
        self.kpis = Indicators(('任务总数', *STATES))
        page.addWidget(self.kpis)
        self.segments = Segments()
        self.progress = Brief()
        page.addWidget(self.segments)
        page.addWidget(self.progress)
        middle, tasks = panel()
        self.filters = QComboBox()
        self.filters.addItems(('全部任务', *STATES))
        self.filters.currentIndexChanged.connect(self.filter)
        tasks.addLayout(row(label('任务执行清单', 'consoleHeading'), None, self.filters))
        self.table = Grid(Rows(('门店','状态','当前阶段','开始时间','耗时','完成时间','安排金额（元）','异常摘要','操作')))
        for i, width in enumerate((147, 78, 97, 83, 73, 83, 106, 175, 101)):
            self.table.setColumnWidth(i, width)
        self.table.setMinimumWidth(285)
        self.table.doubleClicked.connect(self.activate)
        self.table.selectionModel().currentChanged.connect(self.detail)
        from joined_filter_ui import bind_cells
        from joined_filter import Field
        self.joined=bind_cells('daily.execution',middle,tasks,self.table,self.table.source.headers,self.filter,
            compact=True,scope='当次任务 · 统计全批，筛选不重试',mapping={4:Field('seconds','耗时（秒）','number')})
        tasks.addWidget(self.table, 1)
        side, details = panel('执行详情')
        self.detail_title = label('选择一项任务', 'consoleRowTitle')
        self.detail_text = QLabel()
        self.detail_text.setWordWrap(True)
        self.detail_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details.addWidget(self.detail_title)
        details.addWidget(self.detail_text)
        self.once = button('重试该门店', lambda: self.h.retry_stores([self.table.key()]))
        self.open = button('查看该门店结果', self.open_result)
        self.log = button('查看轻量性能日志', lambda: __import__('performance_log_ui').show(self.h))
        details.addWidget(self.once)
        details.addWidget(self.open)
        details.addWidget(self.log)
        details.addStretch(1)
        body = Sections(desk, 'run', middle, right=side, sizes=[736, 285])
        tasks.itemAt(0).layout().addWidget(body.controls()[0])
        tasks.itemAt(0).layout().addWidget(desk.column_menu(self.table, 'run', (0,1,2,4,6,7,8), required=(0, 1)))
        page.addWidget(body, 1)
        self.show_results = button('查看已完成结果', lambda: h.navigate(3))
        self.audit_run = button('审核本轮并签发', self.review_run, True)
        self.audit_run.hide()
        self.difference = button('重算差异与原单', self.show_difference)
        self.difference.hide()
        self.actions = QWidget()
        self.resume_all = button('继续本轮未完成门店', self.continue_stopped)
        self.resume_all.hide()
        self.actions.setLayout(row(h.stop_btn, h.retry_btn, self.resume_all, self.show_results, self.difference, self.audit_run))
        self.last_tick = 0

    def refresh_clock(self):
        now = monotonic()
        if now-self.last_tick >= 1 and any(s['state']=='计算中' for s in self.h.states.values()):
            self.last_tick = now
            self.refresh_rows()

    def scope(self):
        h = self.h
        return h.run_codes or [code for code, state in h.states.items() if state['state'] in STATES]

    def stopped(self):
        h = self.h
        if h.worker or h.input_dirty or h.readonly or not getattr(h,'_manual_calculation',None):
            return []
        return [s for s in self.scope() if s in getattr(h,'_manual_scope',())
                and s in getattr(h,'_calculation_settings',{})
                and h.states.get(s,{}).get('state')=='已停止' and s not in h.results]

    def continue_stopped(self):
        targets = self.stopped()
        if targets:
            self.h.retry_stores(targets)

    def show_difference(self):
        from store_recalc import show
        codes = list(self.scope())
        if len(codes) == 1 and not self.h.worker and codes[0] in self.h.states:
            show(self.h, codes[0])

    def review_run(self):
        from signing_review_ui import open_review
        h = self.h
        codes = list(self.scope())
        if not codes or h.worker or h.input_dirty or h.readonly or any(
                h.states.get(code, {}).get('state') != '已完成' or code not in h.results for code in codes):
            h.status.setText('本轮范围或资料已变化，请查看已完成结果。')
            return
        from work_feedback_ui import checking
        checking(h,f'日常补货 · 正在核对 {len(codes)} 家门店的签发依据')
        h.navigate(3)
        open_review(h, codes)

    def refresh(self):
        h = self.h
        counts = Counter(h.states[s]['state'] for s in self.scope() if s in h.states)
        total = sum(counts.values())
        done = counts['已完成']
        ended = done + counts['计算失败'] + counts['已停止']
        self.kpis.set({'任务总数': total, **{s: counts[s] for s in STATES}})
        self.segments.set_counts(counts)
        summary = (f'成功完成率 {done/total:.1%} · 任务结束率 {ended/total:.1%}'
                   if total else '检查资料并选定门店后开始计算')
        self.progress.update_text(summary)
        self.segments.setToolTip(summary+'\n'+' · '.join(f'{s} {counts[s]}' for s in STATES))
        self.show_results.setEnabled(any(item['state']=='已完成' for item in h.states.values()))
        targets = self.stopped()
        self.resume_all.setVisible(bool(targets))
        self.resume_all.setText(f'继续本轮已停止的 {len(targets)} 家')
        self.resume_all.setToolTip('按原顺序继续本轮已停止门店，包含筛选外。已完成不重算，失败项请另行核对。')
        self.difference.setVisible(bool(done and len(self.scope()) == 1 and not h.worker
                                        and self.scope()[0] in h.production.updates.comparisons))
        self.audit_run.setVisible(bool(total and done == len(self.scope()) and not h.worker
                                       and not h.input_dirty and not h.readonly))
        self.refresh_rows()

    def refresh_rows(self):
        h = self.h
        prior, now = self.table.key(), time()
        rows = {}
        for key in self.scope():
            if key not in h.states:
                continue
            task = h.states[key]
            state = task['state']
            result = fields_for(h.results, key) if state == '已完成' else None
            amount = result['summary']['amount'] if result else None
            original_times = result.get('task',{}) if result else {}
            start = task.get('started_at') or original_times.get('started')
            finish = task.get('finished_at') or original_times.get('finished')
            seconds = elapsed(start, finish, state, now)
            label_for = ('已安排重试' if key in getattr(h,'_queued_retries', ()) else
                         {'计算失败':'重试该门店','已停止':'继续该门店','已完成':'查看结果'}.get(state,'查看详情'))
            tone = TONES[STATES.index(state)] if state in STATES else 'muted'
            step = {'已完成':'计算完成','计算中':'门店计算','排队中':'等待计算位',
                    '计算失败':'计算未完成','已停止':'未继续执行'}.get(state,state)
            rows[key] = (Cell(task['name'], tip=task['name']+' · '+key), Cell(state, tone=tone), step,
                         Cell(clock(start), start), Cell(duration(seconds), seconds), Cell(clock(finish), finish),
                         Cell(f'{amount:,.2f}' if amount is not None else '—', amount),
                         Cell(task['error'] or '—', tone=tone if task['error'] else ''), label_for)
        self.table.source.replace(rows)
        self.filter()
        if prior is not None and self.table.key() != prior:
            self.table.focus_key(prior)
        self.detail()

    def filter(self, *_):
        state = self.filters.currentText()
        rows=self.table.source.values
        items=[s for s,cells in rows.items() if not self.filters.currentIndex() or state == cells[1].text]
        def cells_for(key):
            return tuple((c.sort if i in (4,6) else c.text) if isinstance(c,Cell) else c
                         for i,c in enumerate(rows[key]))
        self.table.proxy.filter_keys(set(self.joined.match_cells(items,cells_for,lambda s:s)))

    def can_retry(self, key):
        h = self.h
        return (key in h.states and h.states[key]['state'] in ('计算失败','已停止')
                and not h.readonly and not h.input_dirty and key not in getattr(h,'_queued_retries',())
                and not (h.worker and h.worker.cancel.is_set()))

    def open_result(self):
        key = self.table.key()
        if self.h.states.get(key, {}).get('state') == '已完成':
            self.h.open_product_decision([key], caption='当前计算完成门店')

    def activate(self, index):
        key = self.table.key(index)
        if index.column() == 8 and self.can_retry(key):
            self.h.retry_stores([key])
        elif self.h.states.get(key, {}).get('state') == '已完成':
            self.open_result()
        else:
            self.detail()

    def detail(self, *_):
        h = self.h
        key = self.table.key()
        self.once.setEnabled(self.can_retry(key))
        task = h.states.get(key)
        self.open.setEnabled(bool(task and task['state']=='已完成'))
        if not task or key not in self.table.source.values:
            self.detail_title.setText('选择一项任务')
            self.detail_text.setText('')
            return
        cells = self.table.source.values[key]
        settings = getattr(h,'_calculation_settings',{}).get(key, {})
        result = fields_for(h.results,key) if task['state']=='已完成' else {}
        if not settings and result:
            settings = result.get('effective_settings') or {}
        frozen = getattr(h,'_calculation_input',None) or {}
        origins = (f"{len(frozen['sales'])} 份已检查建议" if 'sales' in frozen and frozen['sales']
                   else '原作业输入' if frozen else '依据见该门店结果')
        warehouses = frozen.get('catalogs') or (result or {}).get('catalogs', {})
        basis = ' · '.join(f"{w} {c.get('revision','版本未留存')}" for w, c in warehouses.items())
        route = settings.get('supply_route') or {}
        parameters = settings.get('parameter_name') or (settings.get('parameter_preset') or {}).get('name')
        self.detail_title.setText(task['name'])
        self.detail_text.setText(f"{h.job_day} · {key}\n{task['state']} · {cells[2]}\n"
                                 f"开始 {cells[3].text} · 结束 {cells[5].text}\n"
                                 f"已执行 {cells[4].text} · 安排 {cells[6].text} 元\n\n"
                                 f"数据依据：{origins}"+(f'\n{basis}' if basis else '')+
                                 (f"\n供货仓：{' / '.join(str(w) for w in route.values() if w)}" if route else '')+
                                 (f'\n参数依据：{parameters}' if parameters else '')+
                                 (f"\n\n{task['error']}" if task['error'] else ''))
