"""One scheduling entrypoint and focused task actions; no calculation implementation."""
import copy
import threading
from datetime import datetime
from sqlite3 import OperationalError
from timed_task_dispatch import Dispatch
from PySide6.QtCore import QObject,QTimer,Qt
from PySide6.QtWidgets import (QDialog,QWidget,QVBoxLayout,QHBoxLayout,QFormLayout,QTabWidget,
    QTableWidget,QTableWidgetItem,QLineEdit,QComboBox,QSpinBox,QCheckBox,QMessageBox,QProgressBar,QTimeEdit,QDateEdit)
from ui_controls import label,button
from aoxiang_ui_common import Call
import scheduled_replenishment as sr
from scheduled_execution import freeze,require_arranged_stores,Runner,workbench_record,publish_catalogs
from scheduled_platforms import Platforms
from runtime_support import checkpoint


def table(headers):
    t=QTableWidget(0,len(headers));t.setHorizontalHeaderLabels(headers)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.setSelectionMode(QTableWidget.SelectionMode.SingleSelection);t.horizontalHeader().setStretchLastSection(True)
    return t


def fill(t,rows):
    t.setRowCount(len(rows))
    for i,row in enumerate(rows):
        for j,v in enumerate(row):t.setItem(i,j,QTableWidgetItem(str(v)))
    t.resizeColumnsToContents()


def ask(parent,title,text):
    return QMessageBox.question(parent,title,text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)==QMessageBox.StandardButton.Yes


class Manager(QObject):
    def __init__(self,host,layout=None):
        super().__init__(host);self.host=host;self.folder=host.work_repository.path.parent
        self.repo=sr.Repository(host.work_repository.path);self.lock=sr.SchedulerLock(self.folder)
        self.dispatch=Dispatch(self.repo)
        self.active_retry=None
        self.queued_for_execution=False
        self.owner=self.lock.acquire();self.worker=None;self.reader=None;self.publisher=None;self.cancel=None;self.running_id=None;self.closing=False
        self.dialog=None;self.status=label('定时补货：尚未设置','muted');self.schedules=[];self.recent=[]
        self.host.import_page.layout().insertWidget(1,button('定时补货 · 设置与运行记录',self.open))
        from catalog_session_ui import manager
        self.catalog_owner=manager(host).session
        self.timer=QTimer(self);self.timer.setInterval(2000);self.timer.timeout.connect(self.poll)
        host.destroyed.connect(self.shutdown)
        self.trigger_stop=threading.Event()
        self.trigger_thread=None
        self.recovered=not self.owner
        if self.owner:self.start_trigger_owner()
        self.timer.start();QTimer.singleShot(0,self.poll)

    def start_trigger_owner(self):
        self.trigger_thread=threading.Thread(target=self.register_triggers,name='scheduled-triggers',daemon=True)
        self.trigger_thread.start()

    def register_triggers(self):
        import logging
        reason=None
        while not self.trigger_stop.is_set():
            try:
                self.dispatch.plans.due()
                reason=None
            except Exception as exc:
                if reason!=str(exc):
                    reason=str(exc)
                    logging.warning('定时计划登记等待重试: %s',reason)
            if self.trigger_stop.wait(2):break

    def platform(self,cancel):return Platforms(self.folder,self.repo.path,self.host.aoxiang_workflows,self.catalog_owner,cancel)

    def busy(self, *, review=False):
        h=self.host
        pending=getattr(h,'_large_io_dialog',None)
        maintenance=getattr(getattr(h,'aoxiang_workflows',None),'maintenance_depth',0)
        from unattended_resources import configured
        parallel=configured(self.folder)
        return bool(getattr(h,'_data_location_preparing',False) or getattr(h,'worker',None) or pending is not None and not pending._completed and not getattr(pending,'scoped_collection',False) or
                    maintenance or
                    getattr(getattr(h,'browser_startup',None),'workers',None) or
                    not parallel and (h.catalog_sessions.session.lease or getattr(getattr(h,'stockout',None),'worker',None)
                                      or getattr(getattr(h,'timed_workbench',None),'worker',None)) or
                    not parallel and self._allocation_busy(h.jst_generator,review) or getattr(h,'closing',False))

    @staticmethod
    def _allocation_busy(generator,review):
        if not generator.worker:
            return False
        # A 3s empty queue poll can finish before its Qt finished signal is handled.
        # Generator marks active_work before recovery, authorization or allocation.
        # Only review of a frozen run may overlap that idle poll. The load callback
        # rechecks before adoption. Preserve the stricter scheduler admission rule.
        return (not review or getattr(generator,'active_work',None) is not False or
                bool(getattr(generator,'committing',False)))

    def timed_active(self,timed,hub):
        return bool(self.worker or self.publisher or timed.worker or
                    hub and (hub.scheduled_claim if hasattr(hub,'scheduled_claim') else False))

    def poll(self):
        if self.reader or self.closing or getattr(self.host,'_data_location_preparing',False):return
        timed=getattr(self.host,'timed_workbench',None)
        if timed is None:return
        if not self.owner and self.lock.acquire():
            self.owner=True;self.recovered=False;self.start_trigger_owner()
        hub=getattr(self.host,'stockout_hub',None)
        # The trigger owner continues recording due plans independently. On
        # first upgrade, even a WAITING handoff changes the snapshot generation.
        # ProductionTasks releases worker on success, failure and cancellation.
        linking=getattr(self.host,'_startup_directory_check',None)
        if self.owner and getattr(linking,'worker',None) is not None and not self.timed_active(timed,hub):
            self.status.setText('定时计划照常登记，门店档案核对结束后自动接续')
            return
        pending=getattr(self.host,'_large_io_dialog',None)
        manager=getattr(self.host,'aoxiang_workflows',None)
        if (pending is not None and not pending._completed and not getattr(pending,'scoped_collection',False)) or getattr(manager,'maintenance_depth',0):
            self.status.setText('定时任务照常登记，等待当前保存、签发或数据维护结束');return
        active=self.timed_active(timed,hub)
        if not active:self.active_retry=None
        retrying=self.active_retry
        def read(_):
            resources=getattr(self.catalog_owner,'resources',None)
            if resources:resources.check()
            job=None
            if self.owner:
                self.dispatch.recover_and_handoff(timed.repo,recover=not self.recovered and not active)
                self.recovered=True
                if not active or retrying:
                    job=self.dispatch.ready(timed.repo,timed.backend,self.platform(threading.Event()),normal_only=active)
            return self.dispatch.plans.specs(),self.repo.list(limit=50)['items'],job
        task=Call(read,self);self.reader=task

        def done(value):
            self.schedules,self.recent,job=value
            # A serial workstation may defer start until the retained read
            # finishes. Reserve the next turn even before the worker exists.
            self.queued_for_execution=bool(self.owner and not self.closing and job
                and job[0]=='restock' and not self.timed_active(timed,hub)
                and getattr(self.catalog_owner.lease,'background_read',False))
            self.catalog_owner.set_scheduled_queue(self.queued_for_execution)
            if self.closing or not self.owner:return
            if self.timed_active(timed,hub):
                if retrying and job and not job[-1]:
                    self.yield_auto_retry(timed,hub,retrying)
                return
            future=[p['next_at'] for p in self.schedules if p['enabled'] and p.get('next_at')]
            self.status.setText('下次计划 '+min(future)[5:16].replace('T',' ')+'（北京时间）' if future else '定时工作台 · 等待任务')
            if self.busy():return
            if job:
                self.start_dispatch(job,timed,hub)
            else:
                pending=next((r for r in reversed(self.recent) if r['state']=='COMPLETE' and
                              r.get('publication',{}).get('state') in (None,'PUBLISHING')),None)
                if pending and not self.host.loaded and not self.host.job_dirty:self.publish(pending)

        def failed(error):
            if 'locked' in str(error).lower() or 'busy' in str(error).lower():
                self.status.setText('定时检查等待数据库释放，稍后自动重查')
            else:
                self.status.setText('定时任务检查未完成：'+error)
        task.succeeded.connect(done);task.failed.connect(failed)
        task.finished.connect(lambda:self.reader_done(task));task.start()

    def start_dispatch(self,job,timed,hub):
        kind,run,prepared,automatic,retry=job
        rid=run['id']
        from work_repository import Conflict
        try:
            if kind=='restock':
                if automatic:run=self.repo.resume(rid,run['revision'],automatic=True)
                self.start(run,prepared=prepared)
            elif kind=='report':
                if automatic:timed.repo.request(rid,automatic=True)
                timed._start(rid,ready_basis=prepared)
            else:
                if not hub or hub.worker or hub.queued or hub.blocked('hub_scheduled'):return
                claim=self.dispatch.queue.claim(self.repo.clock(),rid=rid,automatic=automatic)
                if not claim:return
                hub.scheduled_claim=claim
                hub.start('hub_scheduled',{**prepared,'scheduled_id':rid,'scheduled_epoch':claim['epoch'],
                           'planned_at':claim['slot'],'planned_day':claim['day']},background=True)
            self.active_retry=kind if retry else None
        except (OperationalError,Conflict,ValueError) as exc:
            self.status.setText('定时任务即将重新核对状态 · '+str(exc))

    def yield_auto_retry(self,timed,hub,kind):
        if kind=='restock' and self.cancel and not self.cancel.is_set():
            self.repo.request_pause(self.running_id,shutdown=True)
            self.cancel.set()
        elif kind=='stockout' and hub.worker and not hub.worker.cancel.is_set():
            hub.pause('正常定时作业已就绪，自动补跑安全让行')
        elif kind=='report' and timed.cancel and not timed.cancel.is_set():
            timed.yield_retry=True
            timed.cancel.set()

    def reader_done(self,task):self.reader=None;task.deleteLater()

    def start(self,run,*,prepared=None):
        if self.worker or self.publisher or self.closing:return
        self.cancel=threading.Event();self.running_id=run['id']
        backend=self.platform(self.cancel)
        task=Call(lambda p:Runner(self.repo,backend,self.folder,self.cancel,p).execute(run['id'],prepared=prepared),self);self.worker=task
        task.progress.connect(self.status.setText);task.failed.connect(lambda e:self.status.setText('定时任务未完成：'+e))
        def finished():
            self.worker=None;self.cancel=None;self.running_id=None;task.deleteLater()
            if center := getattr(self.host, 'production_tasks', None):
                center.schedule()
            if self.closing:QTimer.singleShot(0,self.host.close)
            else:self.poll()
        task.finished.connect(finished);task.start()

    def publish(self,run):
        task=Call(lambda _:publish_catalogs(self.repo,run['id'],self.folder),self);self.publisher=task
        def adopted(value):
            self.status.setText(value[0])
            for catalog in value[1].values():self.host.current_warehouse_adopted(catalog)
        def failed(error):
            prior=self.repo.get(run['id']).get('publication',{})
            self.repo.change(run['id'],publication={**prior,'state':'NEEDS_REVIEW'},message='计算已完成，当前仓资料发布待核对。'+error)
            self.status.setText('计算已完成，当前仓资料发布待核对')
        task.succeeded.connect(adopted);task.failed.connect(failed)
        def finished():self.publisher=None;task.deleteLater()
        task.finished.connect(finished);task.start()

    def pause(self,rid,end=False):
        self.repo.request_pause(rid,end)
        if rid==self.running_id and self.cancel:self.cancel.set()

    def open(self):
        timed=getattr(self.host,'timed_workbench',None)
        if timed:timed.open_schedules()
        else:self.open_history()

    def open_history(self):
        if self.dialog:self.dialog.raise_();self.dialog.activateWindow();return
        self.dialog=Window(self);self.dialog.setModal(not getattr(self.host, 'production_tasks', None))
        if getattr(self.host,'timed_workbench',None):self.dialog.tabs.setTabVisible(0,False)
        self.dialog.finished.connect(lambda _:setattr(self,'dialog',None));self.dialog.show()
        if any(r['state'] in ('COMPLETE','REVIEW','PAUSED','RUNNING') for r in self.recent):self.dialog.tabs.setCurrentIndex(1)

    def review_blocked(self):
        # A complete run may become visible while its catalogs are still
        # being handed to the workbench. Keep the original epoch in view.
        return bool(self.publisher or self.busy(review=True))

    def load_ready(self, rid, epoch):
        """Load the exact frozen run. No takeover while the operator is elsewhere."""
        from PySide6.QtWidgets import QApplication
        from work_repository import today
        h = self.host
        center = h.production_tasks
        if self.review_blocked():
            center.notice('定时补货', '当前作业仍在运行，请稍后从本批接手。')
            return
        if getattr(h,'scheduled_source_run',None) == rid and getattr(self, 'review_epoch', None) == (rid, epoch):
            h.show_section(1)
            h.navigate(3)
            return

        def load(progress, cancel):
            run = self.repo.get(rid)
            if (run['epoch'] != epoch or run['day'] != today() or run['state'] != 'COMPLETE'
                    or run.get('signed_epoch') == epoch):
                raise ValueError('本次定时作业已变化，请刷新首页后核对。')
            checkpoint(cancel)
            record = workbench_record(self.repo, rid)
            checkpoint(cancel)
            latest = self.repo.get(rid)
            if latest['epoch'] != epoch or latest['state'] != 'COMPLETE' or latest.get('signed_epoch') == epoch:
                raise ValueError('核对期间原任务已变化，请重新打开。')
            return record

        before = (h.loaded, h.production)

        def ready(value):
            focus = QApplication.focusWidget()
            if (self.review_blocked() or h.loaded is not before[0] or h.production is not before[1]
                    or not h.home_console.decisions.isVisible() or QApplication.activeModalWidget()
                    or (focus and (focus.inherits('QLineEdit') or focus.inherits('QTextEdit')
                                   or focus.inherits('QAbstractSpinBox') or focus.window() != h))):
                center.notice('定时结果仍保留', '未切换当前作业，可从首页接手本批。')
                return
            if h.leave_current('审核定时补货'):
                self.adopt_run(value, rid, epoch)

        center.submit(load, (), '读取本批定时补货结果', key=('scheduled-review', rid, epoch),
                      success=ready, route=lambda:self.load_ready(rid, epoch), resources=('files',))

    def adopt_run(self, value, rid, epoch):
        h = self.host
        record, basis = value
        h.restore_job(record, owned=True)
        h._calculation_profile = record['payload']['profile']
        h._calculation_input = h.loaded
        h._calculation_settings = copy.deepcopy(basis['jobs'])
        h._calculation_prepared = set(h._calculation_settings)
        h._calculation_uncertain = set()
        self.review_epoch = (rid, epoch)
        h.show_section(1)
        h.navigate(3)
        self.repo.change(rid, epoch=epoch, viewed=True)

    def mark_signed(self):
        from scheduled_snapshots import identity_for
        h = self.host
        rid = getattr(h,'scheduled_source_run',None)
        if not rid or not getattr(self, 'review_epoch', None) or self.review_epoch[0] != rid:
            return
        run = next((r for r in self.recent if r['id'] == rid), None)
        if not run or run['state'] != 'COMPLETE' or run['epoch'] != self.review_epoch[1]:
            return
        for shop in run['stores']:
            code = shop['code']
            original, _, complete = h.production.signed.get(code, (None, None, False))
            if not complete or original is not identity_for(h.results,code):
                return
        self.repo.change(rid, epoch=run['epoch'], signed_epoch=run['epoch'])
        run['signed_epoch'] = run['epoch']

    def prepare_close(self):
        was_closing=self.closing
        self.closing=True;self.timer.stop()
        self.queued_for_execution=False
        self.catalog_owner.set_scheduled_queue(False)
        if self.dialog and self.dialog.editor and self.dialog.editor.worker:
            self.dialog.editor.cancel.set();self.status.setText('等待定时安排保存结束后退出');QTimer.singleShot(500,self.host.close);return False
        if self.worker:
            if self.running_id and not was_closing:
                try:self.repo.request_pause(self.running_id,shutdown=True)
                except (OperationalError,ValueError):
                    self.closing=False
                    QTimer.singleShot(250,self.host.close)
                    return False
                if self.cancel:self.cancel.set()
            self.status.setText('正在安全保存定时进度，下次启动自动续作');return False
        if self.reader or self.publisher:QTimer.singleShot(200,self.host.close);return False
        return True

    def resume_after_cancelled_close(self):self.closing=False;self.timer.start()
    def shutdown(self):
        self.closing=True;self.timer.stop()
        if self.cancel:self.cancel.set()
        # Parent destruction is a final safety net, not a process termination.
        if self.reader:self.reader.wait()
        if self.worker:self.worker.wait()
        if self.publisher:self.publisher.wait()
        self.trigger_stop.set()
        if self.trigger_thread:self.trigger_thread.join()
        self.lock.close()


class Editor(QDialog):
    def __init__(self,parent,manager,existing=None):
        super().__init__(parent);self.m=manager;self.existing=existing;self.worker=None;self.cancel=threading.Event()
        self.setWindowTitle('设置定时补货');self.resize(720,600);v=QVBoxLayout(self)
        v.addWidget(label('选预案、定时间，上班后直接核对签发','title'))
        v.addWidget(label('工作台开启后会自动补登错过的时点。登录或授权失效时，请在连接检查中处理。','muted'))
        self.fields = QWidget()
        form = QFormLayout(self.fields)
        form.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self.fields)
        self.name=QLineEdit();form.addRow('安排名称',self.name)
        import replenishment_plans
        self.plans=replenishment_plans.Repository(manager.repo.path).list();self.plan=QComboBox()
        for p in self.plans:self.plan.addItem(p['name']+' · '+str(len(p['stores']))+'家',p['id'])
        form.addRow('补货预案',self.plan)
        self.clock=QTimeEdit();self.clock.setDisplayFormat('HH:mm');self.clock.setTime(self.clock.time().fromString('06:30','HH:mm'));form.addRow('开始时间（北京时间）',self.clock)
        self.kind=QComboBox();self.kind.addItem('每周重复','weekly');self.kind.addItem('仅指定日期','once');form.addRow('重复方式',self.kind)
        days=QHBoxLayout();self.days=[]
        for i,n in enumerate('一二三四五六日'):
            c=QCheckBox('周'+n);c.setChecked(i<5);days.addWidget(c);self.days.append(c)
        form.addRow('执行星期',days);self.date=QDateEdit();self.date.setCalendarPopup(True);self.date.setDate(self.date.date().currentDate());form.addRow('指定日期',self.date)
        self.workers=QSpinBox();self.workers.setRange(1,4);self.workers.setValue(2)
        lane=QHBoxLayout()
        self.automatic_lanes=__import__('prep_policy').auto_box(self.workers,existing is None or existing.get('automatic_lanes') is True)
        lane.addWidget(self.workers)
        lane.addWidget(self.automatic_lanes)
        lane.addWidget(button('多店准备方式',lambda:__import__('prep_policy').controls(self,manager.repo)))
        form.addRow('同时计算门店数',lane)
        self.catalog_source=QComboBox();self.catalog_source.addItem('本次从聚水潭重新采集','refresh');self.catalog_source.addItem('固定当前默认仓资料','default')
        form.addRow('仓资料采用方式',self.catalog_source)
        from new_product_sources import WAREHOUSES, LABELS, DYNAMIC
        modes = (existing or {}).get('new_product_modes', {})
        self.new_product_sources = {}
        source_row = QHBoxLayout()
        for warehouse in WAREHOUSES:
            selector = QComboBox()
            selector.setObjectName('scheduledNewProductSource' + warehouse)
            for mode, title in LABELS.items():
                selector.addItem(title, mode)
            if existing and warehouse not in modes:
                selector.addItem('沿用原规则', None)
            selected = modes.get(warehouse, None if existing else DYNAMIC)
            selector.setCurrentIndex(selector.findData(selected))
            self.new_product_sources[warehouse] = selector
            source_row.addWidget(label(warehouse))
            source_row.addWidget(selector, 1)
        form.addRow('新品来源', source_row)
        source_note = label('来源决定本月新品，静态使用两仓共用的运营清单。符合门店条件的名单外商品列入往期新品。每轮开始时固定来源。', 'muted')
        source_note.setWordWrap(True)
        form.addRow('', source_note)
        self.note=label('保存并启用时复用已核验的翱象门店和聚水潭仓账号。计算完成后进入人工核对。','muted');self.note.setWordWrap(True);v.addWidget(self.note)
        self.progress=QProgressBar();self.progress.hide();v.addWidget(self.progress)
        self.stop=button('取消本次保存',self.reject);self.stop.hide();v.addWidget(self.stop)
        row=QHBoxLayout();self.enable=button('保存并启用',lambda:self.save(True),True);self.save_only=button('仅保存，不启用',lambda:self.save(False));row.addWidget(self.save_only);row.addWidget(self.enable);v.addLayout(row)
        if existing:
            self.name.setText(existing['name']);self.plan.setCurrentIndex(self.plan.findData(existing['plan_id']));self.clock.setTime(self.clock.time().fromString(existing['time'],'HH:mm'));self.kind.setCurrentIndex(self.kind.findData(existing['kind']))
            self.date.setDate(self.date.date().fromString(existing.get('date',sr.stamp().date().isoformat()),'yyyy-MM-dd'));self.workers.setValue(existing['workers'])
            self.catalog_source.setCurrentIndex(self.catalog_source.findData(existing.get('catalog_source','refresh')))
            for i,c in enumerate(self.days):c.setChecked(i in existing.get('weekdays',[]))
        else:self.name.setText(self.plan.currentText().split(' · ')[0] or '补货安排')
        self.kind.currentIndexChanged.connect(self.kind_changed);self.kind_changed()

    def kind_changed(self):
        once=self.kind.currentData()=='once';self.date.setEnabled(once)
        for d in self.days:d.setEnabled(not once)

    def value(self):
        plan=next((p for p in self.plans if p['id']==self.plan.currentData()),None)
        modes = {warehouse: selector.currentData() for warehouse, selector in self.new_product_sources.items()
                 if selector.currentData() is not None}
        return sr.schedule_value({'name':self.name.text(),'plan_id':self.plan.currentData(),'plan_name':plan['name'] if plan else '', 'stores':plan['stores'] if plan else [],
            'time':self.clock.time().toString('HH:mm'),'kind':self.kind.currentData(),'date':self.date.date().toString('yyyy-MM-dd'),
            'weekdays':[i for i,c in enumerate(self.days) if c.isChecked()],'workers':self.workers.value(),**({'automatic_lanes':True} if self.automatic_lanes.isChecked() else {}),
            'catalog_source':self.catalog_source.currentData(),'new_product_modes':modes,'enabled':False})

    def save(self,enabled):
        if self.worker:
            return
        try:
            value = self.value()
        except ValueError as exc:
            self.note.setText(str(exc))
            return
        value['enabled'] = enabled
        self.cancel = threading.Event()
        self.note.setText('正在检查门店和运行设置…' if enabled else '正在保存安排…')
        self.progress.setRange(0, 0)
        self.progress.show()
        self.stop.show()
        for control in (self.fields, self.enable, self.save_only):
            control.setEnabled(False)

        def action(progress):
            if enabled:
                basis = freeze(self.m.folder, value, sr.stamp().date().isoformat())
                require_arranged_stores(basis, value)
                self.m.platform(self.cancel).check_saved(basis, progress)
                value['reuse_verified_bindings'] = True
            checkpoint(self.cancel)
            return self.m.repo.save_schedule(value, self.existing)

        saved = []
        task = Call(action, self)
        self.worker = task
        task.progress.connect(self.note.setText)
        task.succeeded.connect(saved.append)
        task.failed.connect(self.note.setText)

        def finish():
            self.worker = None
            task.deleteLater()
            self.progress.hide()
            self.stop.hide()
            for control in (self.fields, self.enable, self.save_only):
                control.setEnabled(True)
            if saved:
                self.accept()
                self.m.poll()

        task.finished.connect(finish)
        task.start()

    def reject(self):
        if self.worker:
            self.cancel.set()
            self.note.setText('正在结束本次保存…')
            return
        super().reject()

    def closeEvent(self,e):
        if self.worker:self.reject();e.ignore()
        else:super().closeEvent(e)


class Window(QDialog):
    def __init__(self,manager):
        super().__init__(manager.host);self.m=manager;self.worker=None;self.editor=None;self.offset=0;self.current=None;self.records=[]
        self.checked_stores=set()
        self.setWindowTitle('定时补货');self.resize(1150,780);v=QVBoxLayout(self)
        v.addWidget(label('定时准备，人工签发','title'));v.addWidget(label('电脑和软件保持运行。错过时间不自动补跑；有问题只重试失败项，成功结果保留。','muted'))
        self.tabs=QTabWidget();v.addWidget(self.tabs);a=QWidget();b=QWidget();self.tabs.addTab(a,'执行安排');self.tabs.addTab(b,'运行记录')
        av=QVBoxLayout(a);actions=QHBoxLayout();av.addLayout(actions)
        for text,fn in [('新增安排',lambda:self.edit()),('编辑所选安排',self.edit_selected),('暂停未来执行',self.disable),('今天立即执行一次',self.manual),('删除执行安排',self.delete_schedule)]:actions.addWidget(button(text,fn))
        self.arrangements=table(['安排','补货预案','重复 / 开始时间','下次执行','状态']);av.addWidget(self.arrangements)
        av.addWidget(label('每次运行采用最新保存的参数。预案门店范围变化后，在这里确认并保存安排。关闭窗口后任务继续运行。','muted'))
        bv=QVBoxLayout(b);filters=QHBoxLayout();bv.addLayout(filters);self.query=QLineEdit();self.query.setPlaceholderText('搜索安排或门店');filters.addWidget(self.query)
        self.group=QComboBox()
        for text,data in [('全部记录','all'),('运行 / 暂停','active'),('需处理 / 错过','review'),('有可核对结果','ready'),('已结束','ended')]:self.group.addItem(text,data)
        filters.addWidget(self.group);filters.addWidget(button('查询',self.search));self.query.returnPressed.connect(self.search)
        self.runs=table(['日期 / 安排','状态','当前阶段','完成门店','最新情况']);self.runs.itemSelectionChanged.connect(self.select);bv.addWidget(self.runs,1)
        paging=QHBoxLayout();paging.addWidget(button('上一页',lambda:self.turn(-1)));paging.addWidget(button('下一页',lambda:self.turn(1)));self.page_note=label('');paging.addWidget(self.page_note);bv.addLayout(paging)
        self.detail=label('选择一次任务，查看门店进度。','muted');self.detail.setWordWrap(True);bv.addWidget(self.detail)
        self.bar=QProgressBar();bv.addWidget(self.bar)
        self.stores=table(['勾选','门店','处理状态','金额','说明']);bv.addWidget(self.stores,1)
        from joined_schedule import bind
        bind(self,av,bv)
        self.stores.itemChanged.connect(self.store_checked)
        self.stores.itemSelectionChanged.connect(self.retry_controls)
        choices=QHBoxLayout();bv.addLayout(choices)
        self.check_failures=button('勾选全部未完成门店',lambda:self.check_stores(True));choices.addWidget(self.check_failures)
        self.clear_failures=button('清空勾选',lambda:self.check_stores(False));choices.addWidget(self.clear_failures)
        self.retry_count=label('','muted');choices.addWidget(self.retry_count,1)
        actions=QHBoxLayout();bv.addLayout(actions)
        self.run_actions={}
        for text,fn in [('核对已完成门店',self.open_result),('继续原任务',self.resume),('重试所选失败门店',self.retry),('暂停本次',lambda:self.pause(False)),('结束本次',lambda:self.pause(True)),('删除已结束记录',self.delete)]:
            b=button(text,fn,text=='核对已完成门店')
            b.setEnabled(False)  # The original run is resolved asynchronously by select().
            self.run_actions[text]=b;actions.addWidget(b)
        details=QHBoxLayout();details.addWidget(button('查看所选门店当时参数',self.parameters));details.addWidget(button('查看本次采用仓资料',self.catalog_details))
        details.addWidget(button('本次经营资料',self.source_details))
        details.addWidget(button('采用本任务仓资料为默认',self.publish));details.addWidget(button('按新资料另跑',self.repeat_with_current));bv.addLayout(details)
        self.note=label('','muted')
        self.read_status=label('','muted')
        self.read_status.setWordWrap(True)
        self.read_status.hide()
        notices=QHBoxLayout()
        notices.addWidget(self.note,1)
        notices.addWidget(self.read_status,1)
        v.addLayout(notices)
        bottom=QHBoxLayout();bottom.addWidget(button('刷新',self.refresh));bottom.addWidget(button('关闭',self.close));v.addLayout(bottom)
        self.timer=QTimer(self);self.timer.setInterval(2000);self.timer.timeout.connect(self.refresh);self.timer.start();self.refresh()

    def select_run(self,rid):
        if self.joined.session.draft is not None:
            self.joined.note('请先处理筛选草稿，再接手原任务')
            return
        self.current=rid;self.offset=0
        # The original run may be older than page one. Keep the identifier visible.
        self.query.setText(rid)
        self.group.setCurrentIndex(self.group.findData('all'))
        self.tabs.setCurrentIndex(1)
        from joined_filter import Group
        self.joined.apply(Group())

    def call(self,fn,success=lambda _:None,*,failure=None):
        if self.worker:return
        task=Call(fn,self);self.worker=task;task.succeeded.connect(success);task.failed.connect(failure or self.note.setText)
        def done():
            self.worker=None
            task.deleteLater()
            if self.joined.session.pending: QTimer.singleShot(0,self.refresh)
        task.finished.connect(done);task.start()

    def refresh(self):
        if self.editor:return
        # Capture widget values on GUI thread, never read widgets in a background worker.
        q=self.query.text().strip();g=self.group.currentData();offset=self.offset
        plan=self.joined.plan
        serial=self.joined.session.serial
        hits=[];pending=[]
        def current_query():
            return serial==self.joined.session.serial and offset==self.offset and g==self.group.currentData() and q==self.query.text().strip()
        def failed(error):
            if current_query():
                if self.joined.session.pending:self.joined.fail(error)
                notice('读取定时记录未完成，'+error)
        def read(_):
            from sqlite_write import is_busy
            try:
                if plan:
                    from joined_schedule import predicate
                    return self.m.repo.schedules(),self.m.repo.list(offset=offset,limit=50,query=q,group=g,
                                         projection=predicate(plan,sr.STATES,hits,pending))
                return self.m.repo.schedules(),self.m.repo.list(offset=offset,limit=50,query=q,group=g)
            except OperationalError as exc:
                if not is_busy(exc):raise
                return None
        def notice(text):
            # List polling must never replace a receipt for an operator action.
            self.read_status.setText(text)
            self.read_status.setVisible(bool(text))
        def show(value):
            if not current_query(): return
            if value is None:
                if self.joined.session.pending:self.joined.fail('资料正被占用，原筛选保留')
                notice('本地资料正被占用，列表暂未更新。稍后自动刷新，无需重试。')
                return
            notice('')
            selected=self.current;ai=self.arrangements.currentRow();store_code=self.focused_store()
            prior_id=self.ss[ai]['id'] if 0<=ai<len(getattr(self,'ss',())) else None
            self.ss,page=value;self.total=page['total']
            from joined_filter import Outcome
            self.joined.accept(Outcome(tuple(hits),tuple(pending),page['source_count']) if plan and 'source_count' in page else None)
            ai=next((i for i,r in enumerate(self.ss) if r['id']==prior_id),-1)
            self.arrangements.setCurrentCell(-1,-1)
            current={r['id']:r for r in self.records}
            self.records=[current[r['id']] if r['id'] in current and current[r['id']]['revision']>r['revision'] else r for r in page['items']]
            fill(self.arrangements,[[s['name'],s.get('plan_name') or '预案待核对',('每周 '+''.join('一二三四五六日'[i] for i in s.get('weekdays',[])) if s['kind']=='weekly' else s['date'])+' '+s['time'],(s.get('next_at') or '—')[:16].replace('T',' '),'已启用' if s['enabled'] else '未启用'] for s in self.ss])
            if self.arrange_filter.plan: self.arrange_filter.refresh_rows()
            if ai>=0 and ai<len(self.ss) and not self.arrangements.isRowHidden(ai):self.arrangements.selectRow(ai)
            self.runs.blockSignals(True);fill(self.runs,[[r['day']+' / '+r['schedule']['name'],sr.STATES[r['state']],r['stage'],f"{sum(s['state']=='READY' for s in r['stores'])}/{len(r['stores'])}",r['message']] for r in self.records]);self.runs.blockSignals(False)
            self.page_note.setText(f'共{self.total}次 · 每页50次 · 当前第{self.offset//50+1}页')
            index=next((i for i,r in enumerate(self.records) if r['id']==selected),0 if self.records and not (selected and (plan or q==selected)) else -1)
            if index<0: self.runs.setCurrentCell(-1,-1)
            if index>=0:self.runs.selectRow(index)
            self.select()
            if store_code and index>=0:
                si=next((i for i,s in enumerate(self.records[index]['stores']) if s['code']==store_code),-1)
                if si>=0 and not self.stores.isRowHidden(si):self.stores.selectRow(si)
        self.call(read,show,failure=failed)

    def search(self):self.offset=0;self.refresh()
    def turn(self,n):self.offset=max(0,min(max(0,(getattr(self,'total',0)-1)//50*50),self.offset+n*50));self.refresh()
    def selected(self):
        i=self.runs.currentRow()
        if i<0 or i>=len(self.records):raise ValueError('请先选择任务')
        return self.records[i]
    def schedule(self):
        i=self.arrangements.currentRow()
        if i<0 or i>=len(getattr(self,'ss',[])):raise ValueError('请先选择执行安排')
        return self.ss[i]
    def select(self):
        try:r=self.selected()
        except ValueError:
            self.current=None;self.checked_stores.clear();self.stores.setRowCount(0)
            for b in self.run_actions.values():b.setEnabled(False)
            self.retry_controls();return
        if self.current!=r['id']:self.checked_stores.clear()
        self.current=r['id'];done=sum(s['state']=='READY' for s in r['stores'])
        active=r['state'] in ('RUNNING','PAUSING');counted=r['stage'] in ('计算门店','等待人工核对','已安全停止','需要处理')
        self.bar.setRange(0,(len(r['stores']) or 1) if counted or not active else 0);self.bar.setValue(done)
        elapsed=max(0,int((sr.stamp()-datetime.fromisoformat(r['created'])).total_seconds()))
        self.detail.setText(f"{r['stage']} · {'本次已用 '+str(elapsed//60)+'分'+str(elapsed%60)+'秒 · ' if active else ''}最后业务更新 {r['updated'][11:19]} · {r['message']}\n关闭窗口不会停止任务；停止需等运行中的门店安全完成。")
        allowed={'核对已完成门店':bool(done) and r['state'] not in sr.ACTIVE,'继续原任务':r['state'] in ('REVIEW','PAUSED') and not sr.transferred_only(r),'重试所选失败门店':False,'暂停本次':r['state'] in ('RUNNING','QUEUED'),'结束本次':r['state'] not in ('ENDED','MISSED'),'删除已结束记录':r['state'] in ('ENDED','MISSED')}
        for name,b in self.run_actions.items():b.setEnabled(allowed[name])
        labels={'PENDING':'等待','READY':'可核对','RUNNING':'计算中','FAILED':'需处理','WAITING_MEMORY':'等待内存','TRANSFERRED':'已转次日'}
        failures=self.retryable_stores(r)
        self.checked_stores.intersection_update(failures)
        self.stores.blockSignals(True)
        fill(self.stores,[['',s['name'],labels.get(s['state'],s['state']),f"{s['amount']:,.2f}" if 'amount'in s else '—',s['message']] for s in r['stores']])
        for i,s in enumerate(r['stores']):
            item=self.stores.item(i,0);code=s['code']
            item.setData(Qt.ItemDataRole.UserRole,code)
            if code in failures:
                item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if code in self.checked_stores else Qt.CheckState.Unchecked)
            self.stores.item(i,4).setToolTip(s['message'])
        self.stores.blockSignals(False)
        if self.stores_filter.plan:self.stores_filter.refresh_rows()
        self.retry_controls()

    def focused_store(self):
        row=self.stores.currentRow()
        item=self.stores.item(row,0) if row>=0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def retryable_stores(self,run):
        if run['state'] not in ('REVIEW','PAUSED','ENDED'):return []
        return sr.retryable_codes(run)

    def store_checked(self,item):
        if item.column()!=0:return
        code=item.data(Qt.ItemDataRole.UserRole)
        if item.checkState()==Qt.CheckState.Checked:self.checked_stores.add(code)
        else:self.checked_stores.discard(code)
        self.retry_controls()

    def check_stores(self,select_all):
        self.checked_stores=set(self.retryable_stores(self.selected())) if select_all else set()
        self.select()

    def retry_controls(self):
        try:codes=self.retryable_stores(self.selected())
        except ValueError:codes=[]
        count=len(self.checked_stores.intersection(codes))
        self.check_failures.setEnabled(bool(codes) and count<len(codes));self.clear_failures.setEnabled(bool(count))
        self.run_actions['重试所选失败门店'].setEnabled(bool(count) or self.focused_store() in codes)
        self.retry_count.setText(f'已勾选 {count} 家 · 可重试 {len(codes)} 家')
    def edit(self,existing=None):
        if self.editor:return
        self.editor=Editor(self,self.m,existing);self.editor.finished.connect(lambda _:self.editor_done());self.editor.setModal(True);self.editor.show()
    def editor_done(self):self.editor=None;self.refresh()
    def guard(self,fn):
        try:fn()
        except Exception as e:QMessageBox.warning(self,'操作未完成',str(e))
    def edit_selected(self):self.guard(lambda:self.edit(self.schedule()))
    def disable(self):
        def act():
            s=self.schedule();self.m.repo.save_schedule({**s,'enabled':False},s);self.refresh()
        self.guard(act)
    def delete_schedule(self):
        def act():
            s=self.schedule()
            if ask(self,'删除执行安排',s['name']+'：取消未来触发，已经开始的任务和历史结果保留。'):
                self.m.repo.delete_schedule(s);self.refresh()
        self.guard(act)
    def manual(self):
        def act():
            s=self.schedule()
            if not sr.has_verified_bindings(s):raise ValueError('请编辑安排并保存启用，再执行一次')
            source='固定当前默认仓资料' if s.get('catalog_source')=='default' else '从聚水潭重新采集仓资料'
            if ask(self,'今天执行一次',f'按该预案获取门店建议，{source}并计算，完成后等待人工核对。继续？'):
                self.m.repo.manual(s);self.tabs.setCurrentIndex(1);self.refresh();self.m.poll()
        self.guard(act)

    def repeat_with_current(self):
        def act():
            r=self.selected()
            if r['state'] in sr.ACTIVE:raise ValueError('请等待原任务到安全点，再按新资料另跑')
            if not ask(self,'按新资料另跑','按原安排预案建立新任务，采用新任务读取时的默认仓资料。原运行和已保存结果可继续查看。'):return
            s={**r['schedule'],'catalog_source':'default'}
            new=self.m.repo.manual(s,repeated_from=r['id'])
            self.note.setText('新任务 '+new['id']+' 已排队');self.m.poll();self.refresh()
        self.guard(act)
    def queue_resume(self,codes=None):
        r=self.selected()
        try:saved=self.m.repo.resume(r['id'],r['revision'],codes)
        except OperationalError as e:
            if 'locked' not in str(e).lower() and 'busy' not in str(e).lower():raise
            self.note.setText('数据库正在保存其他作业。本次未排入，请稍后重试。');return
        self.records[self.runs.currentRow()]=saved
        self.select();self.note.setText(saved['message']);self.m.poll();self.refresh()

    def resume(self):self.guard(self.queue_resume)
    def retry(self):
        def act():
            possible=self.retryable_stores(self.selected())
            codes=[code for code in possible if code in self.checked_stores]
            if not codes and self.focused_store() in possible:codes=[self.focused_store()]
            if not codes:raise ValueError('请勾选或选中尚未完成的门店')
            self.queue_resume(codes)
        self.guard(act)
    def pause(self,end):
        def act():
            r=self.selected()
            if end and not ask(self,'结束本次任务','保留已完成文件和结果，停止剩余步骤。不会删除草稿或签发；平台未决提交仍需核对。'):return
            self.m.pause(r['id'],end)
        self.guard(act);self.refresh()
    def delete(self):
        def act():
            r=self.selected()
            if r['id']==getattr(self.m.host,'scheduled_source_run',None):
                raise ValueError('工作台正在使用本次运行的原快照。请保存需要的草稿并切换作业后，再删除本次记录。')
            if ask(self,'删除本次记录',r['day']+' '+r['schedule']['name']+'：删除任务及其独立结果引用；已保存草稿、原文件和签发保持。'):
                self.m.repo.delete_run(r['id'],r['revision'])
        self.guard(act);self.refresh()
    def open_result(self):
        def act():
            r=self.selected();h=self.m.host
            if self.m.busy():raise ValueError('工作台有正在执行的操作，请结束后核对')
            if not h.leave_current():return
            def adopt(value):
                self.m.adopt_run(value,r['id'],r['epoch'])
                self.accept()
            self.call(lambda _:workbench_record(self.m.repo,r['id']),adopt)
        self.guard(act)
    def parameters(self):
        def act():
            r=self.selected();i=self.stores.currentRow()
            if i<0:raise ValueError('请选择门店')
            code=r['stores'][i]['code']
            def display(basis):
                if not basis:raise ValueError('尚未冻结参数')
                from automation_jobs import parameters
                job=basis['jobs'][code];rows=[['预算','不限预算' if job['budget'] is None else str(job['budget'])+'元','门店已保存设置'],['主仓',job['supply_route']['primary'],'门店已保存设置'],['从仓',job['supply_route']['secondary'] or '无','门店已保存设置'],['必卖清单',basis['profile']['name'],'任务开始时冻结']]
                rows.extend([x['parameter'],str(x['value'])+' '+x['unit'],x['source']] for x in parameters(basis['records'][code]))
                d=QDialog(self);d.setWindowTitle(r['stores'][i]['name']+' · 当时生效参数');d.resize(850,650);v=QVBoxLayout(d);t=table(['业务参数','当时值','来源']);fill(t,rows);v.addWidget(t);v.addWidget(button('关闭',d.accept));d.exec()
            self.call(lambda _:self.m.repo.value(r['id'],'basis'),display)
        self.guard(act)
    def publish(self):
        def act():
            r=self.selected()
            if self.m.host.loaded or self.m.busy():raise ValueError('当前工作台已载入数据或正在操作，请先保存并关闭当前草稿')
            if not ask(self,'发布当前仓资料','采用本任务已验证的仓资料，供后续补货检查和新分配使用。已有分配批次继续使用原库存。采集期间同仓如有更新，请核对当前资料。'):return
            def apply(p):return publish_catalogs(self.m.repo,r['id'],self.m.folder)
            def adopted(result):
                self.note.setText(result[0])
                for catalog in result[1].values():self.m.host.current_warehouse_adopted(catalog)
            self.call(apply,adopted)
        self.guard(act)

    def source_details(self):
        def act():
            from operating_data.scope import scheduled_rows
            run=self.selected()
            def display(rows):
                from interaction_ui import show_rows
                show_rows(self,'本次经营资料 · '+run['day'],
                          ['门店','门店编码','业务日','本次来源','读取方式','库存观测','原始行数',
                           '版本或原件摘要','平台任务','原采集号','账号摘要','办理状态'],rows,
                          '仅查看本次冻结记录。原任务沿原号接续，新一轮按计划重新取数。')
            self.call(lambda _:scheduled_rows(self.m.repo,run),display)
        self.guard(act)

    def catalog_details(self):
        def act():
            r=self.selected()
            def read(_):
                from scheduled_execution import adopted_catalogs
                from warehouse_catalog import Repository
                basis=self.m.repo.value(r['id'],'basis',{});warehouses=basis.get('warehouses',[])
                used=adopted_catalogs(self.m.repo,r['id'],warehouses)
                current=Repository(self.m.folder).snapshots(warehouses)[0]
                receipts=r.get('catalog_adoptions',{})
                return [[wh,used.get(wh,{}).get('revision','待采用'),current.get(wh,{}).get('revision','未留存'),
                         receipts.get(wh,{}).get('adopted_at','未留存'),used.get(wh,{}).get('source_path',''),
                         used.get(wh,{}).get('source_sha256','')] for wh in warehouses]
            def display(rows):
                from interaction_ui import show_rows
                show_rows(self,'本次采用仓资料',['仓库','本次版本','当前默认版本','本次采用时间','原件','原件SHA-256'],rows,
                          '原任务沿用本次采用的完整仓资料。新运行按自己的采用方式取资料。')
            self.call(read,display)
        self.guard(act)
    def closeEvent(self,e):
        if self.worker or self.editor and self.editor.worker:self.note.setText('请等待当前读取或核验安全结束');e.ignore()
        else:self.timer.stop();super().closeEvent(e)
