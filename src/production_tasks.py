"""Present the existing workers and durable business queues in one modeless window."""
from dataclasses import dataclass
from datetime import datetime
from itertools import count
from time import monotonic

from PySide6.QtCore import QObject, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QVBoxLayout

from business_ui import grid
from readable_ui import failure_message
from ui_controls import button, label
from ui_tasks import Worker
from work_feedback import setup,process_note,event as progress_event,count_local


LABELS = {
    'RUNNING': '正在运行', 'QUEUED': '排队中', 'WAITING': '等待资源',
    'REVIEW': '待人工处理', 'PARTIAL': '部分完成', 'FAILED': '执行失败',
    'COMPLETE': '已完成', 'CANCELLED': '已停止', 'PAUSED': '已暂停',
}
ACTIVE = {'RUNNING', 'QUEUED', 'WAITING'}
DURABLE = {
    'YIELDED': 'WAITING', 'READY': 'REVIEW', 'COMPLETED': 'COMPLETE',
    'COMPLETED_WITH_ERRORS': 'PARTIAL', 'MISSED': 'REVIEW', 'ENDED': 'CANCELLED',
    'SUCCEEDED': 'COMPLETE', 'INTERRUPTED': 'REVIEW', 'NEEDS_REVIEW': 'REVIEW',
}


@dataclass(eq=False)
class Item:
    id: str
    title: str
    scope: str
    route: object
    recover: object
    worker: object
    resources: frozenset
    created: float
    state: str = 'QUEUED'
    message: str = '等待调度'
    started: float = 0
    ended: float = 0
    waiting_since: float = 0
    waited: float = 0
    committing: bool = False
    cancellable: bool = True
    progress: str = ''
    outcome: object = None
    key: object = None
    order_refs: frozenset = frozenset()
    jst_online: frozenset = frozenset()
    advanced: frozenset = frozenset()
    pulse: object = None

    @property
    def can_stop(self):
        return bool(self.worker and self.state in ACTIVE and self.cancellable
                    and not self.committing and not self.worker.cancel.is_set())

    def status(self):
        return LABELS.get(self.state, self.state)

    def elapsed(self):
        now = monotonic()
        queue = (self.started or self.ended or now) - self.created
        wait = self.waited + (now - self.waiting_since if self.waiting_since else 0)
        running = (self.ended or now) - self.started - wait if self.started else 0
        return queue + wait, max(0, running)

    def times(self):
        return tuple(f'{part:.1f} 秒' for part in self.elapsed())


def resolve_review(center, kind, online, message):
    """Retire just the completed step, and only after its last warehouse moved on."""
    completed = frozenset(online)
    if not completed:
        return
    changed = False
    for item in center.items:
        if (item.state != 'REVIEW' or not item.jst_online or not item.key
                or item.key[0] != kind or not completed.intersection(item.jst_online)):
            continue
        item.advanced |= completed.intersection(item.jst_online)
        remaining = item.jst_online - item.advanced
        if remaining:
            item.message = f'{len(item.advanced)} 张已进入后续环节，另 {len(remaining)} 张仍待处理。'
        else:
            item.state, item.message = 'COMPLETE', message
        changed = True
    if changed:
        center.changed.emit()
        center.decisions_changed.emit()


class Center(QObject):
    changed = Signal()
    activity = Signal(object)
    decisions_changed = Signal()
    order_activity_changed = Signal()
    allocation_committed = Signal(object, object)  # committed warehouse, originating page (if known)

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.items = []
        self.serial = count(1)
        self.window = None
        self.views = {}
        self.closing = False
        self.dispatch_pending = False
        self.history = []
        self.decisions = {}
        self.allocation_pending = {}
        self.allocation_routes = {}

    def publish_decision(self, decision, valid):
        self.decisions[decision.key] = (decision, valid)
        self.decisions_changed.emit()

    def business_decisions(self):
        for key, (decision, valid) in tuple(self.decisions.items()):
            if valid():
                yield decision
            else:
                self.decisions.pop(key, None)

    def track(self, worker, title, *, scope='', route=None, recover=None, resources=(),
              outcome=None, cancellable=True, key=None, order_refs=(), jst_online=()):
        item = Item(f'local-{next(self.serial)}', title, scope, route, recover, worker,
                    frozenset(resources), monotonic(), outcome=outcome, cancellable=cancellable, key=key,
                    order_refs=frozenset(order_refs), jst_online=frozenset(jst_online))
        item.pulse=setup(item)
        self.items.insert(0, item)
        if item.order_refs:
            self.order_activity_changed.emit()
        for signal, slot in (('activity',lambda data:self.business_progress(item,data)),
                             ('status', lambda message: self.progress(item, message)),
                             ('row_progress', lambda n, total: self.count(item, n, total)),
                             ('waiting', lambda value: self.waiting(item, value)),
                             ('commit_state', lambda value: self.commit_state(item, value)),
                             ('success', lambda result: self.success(item, result)),
                             ('failed', lambda error: self.failed(item, error)),
                             ('cancelled', lambda: self.cancelled(item))):
            if hasattr(worker, signal):
                getattr(worker, signal).connect(slot, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(lambda: self.finished(item), Qt.ConnectionType.QueuedConnection)
        self.activity.emit(item)
        self.changed.emit()
        self.schedule()
        return item

    def submit(self, fn, args, title, *, success=None, failed=None, finished=None,
               business_event=None, **options):
        if self.closing or self.host.closing:
            return None
        if options.get('key') is not None:
            active = next((item for item in self.items if item.worker and item.key == options['key']), None)
            if active:
                self.activity.emit(active)
                return active
        worker = Worker(fn, args, self)
        if success:
            worker.success.connect(success, Qt.ConnectionType.QueuedConnection)
        if failed:
            worker.failed.connect(failed, Qt.ConnectionType.QueuedConnection)
        if business_event:
            worker.business_event.connect(business_event, Qt.ConnectionType.QueuedConnection)
        item = self.track(worker, title, **options)
        if finished:
            worker.finished.connect(lambda: finished(item), Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(worker.deleteLater)
        return item

    def schedule(self):
        if not self.dispatch_pending:
            self.dispatch_pending = True
            QTimer.singleShot(0, self, self.dispatch)

    def dispatch(self):
        self.dispatch_pending = False
        busy = set().union(*(item.resources for item in self.items if item.worker and item.started))
        if getattr(getattr(self.host, 'scheduled', None), 'worker', None):
            busy.add('calculation')
        for item in reversed(self.items):
            if not item.worker or item.started:
                continue
            if not item.worker.cancel.is_set() and busy & item.resources:
                other=next((s.title for s in self.items if s.worker and s.started and item.resources & s.resources),None)
                item.message = '等待'+(other or ('定时补货' if 'calculation' in item.resources else '同类本地作业'))+'完成'
                item.pulse.enter('queue',monotonic(),item.message)
                self.activity.emit(item)
                continue
            item.started = monotonic()
            item.pulse.enter('run',item.started)
            item.state = 'RUNNING'
            item.message = '准备执行'
            if not item.worker.cancel.is_set():
                busy.update(item.resources)
            item.worker.start()
            self.activity.emit(item)
        self.changed.emit()

    def business_progress(self,item,data):
        if item.pulse and not item.ended:
            progress_event(item.pulse,data,monotonic())
            self.activity.emit(item)

    def progress(self, item, message):
        item.message = str(message)
        if item.pulse:
            process_note(item.pulse,item.message,monotonic())
        self.activity.emit(item)
        self.changed.emit()

    def count(self, item, current, total):
        if total:
            item.progress = f'{current}/{total}'
            if item.pulse:
                count_local(item.pulse,current,total,monotonic())
                self.activity.emit(item)

    def commit_state(self, item, value):
        item.committing = value
        self.activity.emit(item)
        self.changed.emit()

    def waiting(self, item, waiting):
        if waiting:
            if not item.waiting_since:
                item.waiting_since = monotonic()
                if item.pulse and item.pulse.mode!='stop':
                    item.pulse.enter('resource',item.waiting_since)
            item.state = 'WAITING'
        elif item.waiting_since:
            item.waited += monotonic() - item.waiting_since
            item.waiting_since = 0
            item.state = 'RUNNING'
            if item.pulse and item.pulse.mode=='resource':
                item.pulse.enter('run',monotonic())
        self.activity.emit(item)
        self.changed.emit()

    def success(self, item, result):
        if item.outcome:
            try:
                item.state, item.message = item.outcome(result)
            except Exception:
                import logging
                logging.exception('后台作业结果摘要生成失败')
                item.state, item.message = 'REVIEW', '作业已退出，请查看原作业核对已保存的结果'
        else:
            item.state, item.message = 'COMPLETE', '作业已完成，可返回原页面查看'

    def failed(self, item, error):
        item.state, item.message = 'FAILED', failure_message(str(error))

    def cancelled(self, item):
        item.state, item.message = 'CANCELLED', '后续动作已停止，可查看已保存结果和原任务'

    def finished(self, item):
        if item.outcome and not hasattr(item.worker, "success"):
            self.success(item, None)
        elif item.state in ACTIVE:
            if item.worker.cancel.is_set():
                self.cancelled(item)
            else:
                self.success(item, None)
        if item.waiting_since:
            item.waited += monotonic() - item.waiting_since
            item.waiting_since = 0
        item.ended = monotonic()
        item.worker = None
        if item.pulse:
            item.pulse.finish(item.ended,success=item.state=='COMPLETE')
            self.activity.emit(item)
        if item.order_refs and not self.closing:
            self.order_activity_changed.emit()
        item.outcome = None
        self.items = self.items[:100] + [i for i in self.items[100:] if i.worker]
        self.schedule()
        if self.closing:
            QTimer.singleShot(0, self.host, self.host.close)
        from performance_log import background_task
        queued, elapsed = item.elapsed()
        background_task(queued, elapsed, item.state)
        if not self.host.closing:
            self.notice(item.title, item.message)
            self.decisions_changed.emit()

    def stop(self, item):
        if item.can_stop:
            item.worker.cancel.set()
            item.message = '已请求停止剩余动作，等待安全退出'
            if item.pulse:
                item.pulse.enter('stop',monotonic(),item.message)
            self.activity.emit(item)
            self.schedule()

    def notice(self, title, message):
        self.host.statusBar().showMessage(f'{title} · {message}', 12000)
        self.changed.emit()

    def show_view(self, key, factory, *, visible=True):
        view = self.views.get(key)
        if view is None:
            view = factory()
            self.views[key] = view
            view.managed_background = True
            view.finished.connect(lambda _: self.remove_view(key, view))
        if visible:
            view.show()
            view.raise_()
        return view

    def remove_view(self, key, view):
        if self.views.get(key) is view:
            del self.views[key]
        view.deleteLater()
        if self.closing:
            QTimer.singleShot(0, self.host, self.host.close)

    def set_history(self, history):
        self.history = history
        self.changed.emit()

    def open(self):
        if self.window is None:
            self.window = TaskWindow(self)
        self.window.refresh()
        self.window.show()
        self.window.raise_()

    def prepare_close(self):
        self.closing = True
        views = [v for v in self.views.values() if hasattr(v,'prepare_workbench_close')]
        for view in views:
            view.prepare_workbench_close()
        workers = [i for i in self.items if i.worker]
        for item in workers:
            if item.can_stop:
                self.stop(item)
        return not workers and not views

    def resume(self):
        self.closing = False


class TaskWindow(QDialog):
    def __init__(self, center):
        super().__init__(center.host)
        self.center = center
        self.setObjectName('productionTaskCenter')
        self.setWindowTitle('后台作业中心')
        self.resize(1080, 600)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.addItem('全部任务', '')
        for state, name in LABELS.items():
            self.filter.addItem(name, state)
        self.filter.currentIndexChanged.connect(self.refresh)
        controls.addWidget(self.filter)
        controls.addStretch()
        controls.addWidget(button('收起', self.hide))
        layout.addLayout(controls)
        self.table, self.model = grid(self, ('任务', '范围', '状态', '进度', '排队／等待', '执行用时'),
                                      preferred_widths=(215, 220, 112, 90, 112, 112))
        from joined_filter import Field
        from joined_filter_ui import FilterBar
        fields = (
            Field('title', '任务', column=0), Field('scope', '范围', column=1, private=True),
            Field('state', '状态','enum', choices=tuple(LABELS.values()), column=2),
            Field('progress','进度', column=3), Field('message','处理提示', private=True),
            Field('wait','排队和等待','number','秒',column=4), Field('duration','执行用时','number','秒',column=5),
        )
        self.joined = FilterBar('jobs.center', fields, self, table=self.table, pins=('state','title'),
                                compact=True, scope_note='在上方状态内查找 · 仅查看，停止或恢复须选中原任务')
        self.joined.changed.connect(self.refresh)
        layout.addWidget(self.joined)
        self._missing_id = None
        self.table.selectionModel().currentChanged.connect(self.update_detail)
        self.table.doubleClicked.connect(lambda _: self.open_selected())
        layout.addWidget(self.table, 1)
        self.note = label('', 'muted')
        self.note.setWordWrap(True)
        self.note.setMinimumHeight(44)
        layout.addWidget(self.note)
        actions = QHBoxLayout()
        self.stop_btn = button('停止后续动作', self.stop)
        self.recover_btn = button('恢复原任务', self.recover)
        self.open_btn = button('打开原作业 / 处理', self.open_selected, True)
        for action in (self.stop_btn, self.recover_btn, self.open_btn):
            actions.addWidget(action)
        layout.addLayout(actions)
        self.rows = []
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(320)
        self.refresh_timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_timer.start()

    def hideEvent(self, event):
        self.refresh_timer.stop()
        super().hideEvent(event)

    def item(self):
        row = self.table.currentIndex().row()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def refresh(self, *_):
        item = self.item()
        identity = item.id if item else self._missing_id
        bar = self.table.verticalScrollBar()
        scroll = bar.value()
        wanted = self.filter.currentData()
        rows = [i for i in self.center.items if not wanted or wanted == i.state]
        for data in self.center.history:
            state = DURABLE.get(data['status'], data['status'])
            if wanted and state != wanted:
                continue
            at = data.get('at')
            context = (at.strftime('%m-%d %H:%M')+' · ' if isinstance(at, datetime) else '') + data['note']
            rows.append(Item(f'{data["target"]}-{data["key"]}', data['title'], data['scope'],
                             lambda r=data: self.center.host.home_console.open_row(r),
                             None, None, frozenset(), 0, state=state, message=context))
        # Take a single time sample for displayed seconds and comparisons. History
        # records have no timer and stay unknown even in a “duration = 0” filter.
        values = [(i.title, i.scope, i.status(), i.progress,
                   *(i.times() if i.created else ('—', '—'))) for i in rows]
        def fact(n):
            title, scope, state, progress, wait, duration = values[n]
            return dict(title=title, scope=scope, state=state, progress=progress or None,
                        message=rows[n].message, wait=wait.removesuffix(' 秒'),
                        duration=duration.removesuffix(' 秒'))
        keep = self.joined.match(range(len(rows)), fact)
        self.rows = rows = [rows[n] for n in keep]
        selection = self.table.selectionModel()
        with QSignalBlocker(selection):
            self.model.replace([values[n] for n in keep])
            row = next((n for n, i in enumerate(rows) if i.id == identity), -1)
            if row < 0 and identity is None and rows:
                row = 0
            self._missing_id = identity if row < 0 else None
            if row >= 0:
                self.table.setCurrentIndex(self.model.index(row, 0))
                self.table.selectRow(row)
            else:
                self.table.setCurrentIndex(self.model.index(-1, -1))
                self.table.clearSelection()
            bar.setValue(scroll)
        self.update_detail()

    def update_detail(self, *_):
        item = self.item()
        self.note.setText(item.message if item else
                          '原任务已移出当前范围，请重新选择。' if self.rows else '当前筛选下没有任务。')
        self.stop_btn.setEnabled(bool(item and item.can_stop))
        self.recover_btn.setEnabled(bool(item and item.recover and item.state in {'FAILED','PARTIAL','CANCELLED','PAUSED','REVIEW'}))
        self.open_btn.setEnabled(bool(item and item.route))

    def stop(self):
        if item := self.item():
            self.center.stop(item)
            self.refresh()

    def recover(self):
        if (item := self.item()) and item.recover:
            item.recover()

    def open_selected(self):
        if (item := self.item()) and item.route:
            self.hide()
            item.route()
