"""One bounded background consumer per window; no modal post-import barrier."""
from PySide6.QtCore import QObject,QTimer,Signal
from PySide6.QtWidgets import QHBoxLayout,QProgressBar,QApplication
from ui_controls import button,label
from ui_tasks import Worker
import jst_tasks


class Generator(QObject):
    work_started = Signal()

    def __init__(self,host,layout):
        super().__init__(host);self.host=host;self.worker=None;self.committing=False;self.stopped=False;self.active_work=False
        row=QHBoxLayout();self.note=label('回传确认后进入待分配；准备本批订单和库存后自动连续分配，不自动确认付款。','muted')
        row.addWidget(self.note,1);self.bar=QProgressBar();self.bar.setMaximumWidth(180);self.bar.setRange(0,1);row.addWidget(self.bar)
        self.stop=button('停止后续生成',self.cancel);self.resume=button('选择批次继续',lambda:host.followup.open_stage('jst'));self.stop.setEnabled(False)
        self.bar.hide()
        self.work_started.connect(self.started)
        row.addWidget(self.stop);row.addWidget(self.resume)
        row.addWidget(button('查看分配结果',lambda:host.followup.open_stage('jst')));layout.addLayout(row)
        self.timer=QTimer(self);self.timer.setInterval(3000);self.timer.timeout.connect(self.tick);self.timer.start()
        QTimer.singleShot(500,self,self.tick)
    def start(self):self.stopped=False;self.tick()
    def tick(self):
        h=self.host
        modal=QApplication.activeModalWidget();io=getattr(h,'_large_io_dialog',None)
        if self.worker or self.stopped or h.closing or getattr(h,'_data_location_preparing',False) or h.worker or (io and not io.property('jstResults')) or (modal and not modal.property('jstResults')):return
        self.active_work=False
        w=Worker(self.drain,(h.work_repository.path,h.repository.folder),self);self.worker=w
        w.activity.connect(self.recovery_progress)
        w.business_event.connect(self.committed)
        w.status.connect(self.note.setText);w.row_progress.connect(self.progress);w.commit_state.connect(self.boundary)
        w.success.connect(self.ready);w.failed.connect(lambda s:self.note.setText('回传已保存；生成未完成：'+s))
        w.cancelled.connect(lambda:self.note.setText('自动生成已停止；已保存单保留，未完成可继续。'))
        w.finished.connect(self.finished);w.start()
    def started(self):
        if self.worker and self.active_work:
            self.stop.setEnabled(not self.committing and not self.stopped)
            self.resume.setEnabled(False)
    def recovery_progress(self,data):
        if strip:=getattr(self.host,'work_strip',None):
            strip.resume_allocation(data,self.worker)
    def drain(self,path,folder,progress,cancel):
        # Empty periodic queue checks are not an executing allocation task.
        # This plain state flag is set before the first real batch operation;
        # no widget is accessed from the worker thread.
        def before_work():
            if not self.active_work:
                self.active_work=True
                self.work_started.emit()
        return jst_tasks.drain(path,folder,progress,cancel,before_work=before_work)
    def progress(self,n,total):self.bar.show();self.bar.setRange(0,max(total,1) if total else 0);self.bar.setValue(n)
    def boundary(self,active):self.committing=active;self.stop.setEnabled(not active and not self.stopped)
    def cancel(self):
        self.stopped=True
        if self.worker:self.worker.cancel.set()
        self.stop.setEnabled(False);self.note.setText('正在停止；当前原子提交完成后退出，已生成文件可继续导出。')
    def committed(self, event):
        signal = getattr(getattr(self.host, 'production_tasks', None), 'allocation_committed', None)
        if signal is not None and not self.host.closing:
            signal.emit(event, None)
    def ready(self,rows):
        if not rows:return
        if strip:=getattr(self.host,'work_strip',None):
            for receipt in rows:
                strip.allocation_result(receipt)
        errors=[r['error'] for r in rows if r.get('error')]+[e['error'] for r in rows for e in r.get('errors',[])]
        count=sum(len(r.get('generated',[]))+len(r.get('zero',[])) for r in rows)
        retry=sum(1 for r in rows if r.get('retry_at'))
        details=next((r['recovery_warning'] for r in rows if r.get('recovery_warning')),'')
        follow=[row for r in rows for row in r.get('prepare_recovered',())]
        if follow and not self.host.closing:
            self.host.fulfillment.get_page('jst').queue_platform(follow,True)
        next_step=f'已交接 {len(follow)} 张制表和预览，尚未确认导入' if follow else '可在分配结果页导出'
        if retry:next_step=details
        elif errors:next_step=f'有 {len(errors)} 项待核 · '+errors[0]
        elif details:next_step=details
        self.note.setText(f'本轮已核实保存 {count} 单 · '+next_step)
        if self.host.closing:
            return
        self.host.home_tasks.invalidate()
        if self.host.followup.isVisible():
            self.host.followup.query(keep_page=True)
    def finished(self):
        if self.active_work:
            if strip:=getattr(self.host,'work_strip',None):
                for item in tuple(strip.entries.values()):
                    if item.worker is self.worker and 'allocation' in item.pulse.origins:
                        strip.allocation_result(dict(batch_id=item.id,cancelled=self.stopped,
                            error='' if self.stopped else '原批已停止等待，保存结果待核'))
            self.committed({})  # Include final batch status even after stop or recovery.
        w=self.worker;self.worker=None;self.committing=False;self.active_work=False;w.deleteLater();self.bar.setVisible(False)
        self.stop.setEnabled(False);self.resume.setEnabled(True)
        if self.host.closing:QTimer.singleShot(0,self.host,self.host.close)
