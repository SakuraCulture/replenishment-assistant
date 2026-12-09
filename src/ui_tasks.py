"""Thread workers and shared task lifecycle, with explicit host UI callbacks."""
import logging,threading
import performance_log
from diagnostics import task_failure
from PySide6.QtCore import Signal,QThread
from PySide6.QtWidgets import QMessageBox
import engine,batch_service
from export_progress import RowProgress

class Worker(QThread):
    status=Signal(str);row_progress=Signal(int,int);success=Signal(object);failed=Signal(str);cancelled=Signal()
    commit_state=Signal(bool);business_event=Signal(object)
    file_checks=Signal(object)
    def __init__(self,fn,args,parent):super().__init__(parent);self.fn=fn;self.args=args;self.cancel=threading.Event()
    def run(self):
        last=['准备操作']
        try:
            with performance_log.begin(performance_log.callable_name(self.fn)) as metrics:
                def report(message):
                    last[0]=str(message)
                    metrics.progress(message)
                    if hasattr(message,'active'):self.commit_state.emit(message.active)
                    if hasattr(message,'business_event'):self.business_event.emit(message.business_event)
                    self.row_progress.emit(message.current,message.total) if isinstance(message,RowProgress) else self.row_progress.emit(0,0)
                    self.status.emit(last[0])
                result=self.fn(*self.args,progress=report,cancel=self.cancel)
                owner=self.parent()
                if hasattr(owner,'work_repository'):
                    from source_archive import retained_import
                    retained_import(self.fn,self.args,result,owner.work_repository.path,report,self.cancel)
                if self.fn is batch_service.load:engine.checkpoint(self.cancel)
                self.success.emit(result)
        except engine.Cancelled:self.cancelled.emit()
        except Exception as e:
            try:logging.exception('操作失败')
            except Exception:pass
            if isinstance(e, batch_service.NoReadableSales):
                self.file_checks.emit(e.files)
            self.failed.emit(task_failure(e,last[0]))


class BatchWorker(QThread):
    changed=Signal(str,str,object,str);failed=Signal(str)
    def __init__(self,loaded,jobs,profile,workers,parent):
        super().__init__(parent);self.loaded=loaded;self.jobs=jobs;self.profile=profile;self.workers=workers;self.cancel=threading.Event()
    def run(self):
        try:
            with performance_log.begin('calculation.batch') as metrics:
                completed=0
                def notify(store,state,result,error):
                    nonlocal completed
                    if state in ('已完成','计算失败','已停止'):
                        completed+=1;metrics.progress(RowProgress('门店计算'+state,completed,len(self.jobs)))
                    elif state=='排队中':metrics.progress('门店计算等待内存')
                    else:metrics.progress('门店计算中')
                    self.changed.emit(store,state,result,error)
                batch_service.run(self.loaded,self.jobs,self.profile,self.workers,notify,self.cancel,borrow_input=True)
        except Exception as exc:
            from diagnostics import failure
            self.failed.emit(failure(exc,stage='批次调度'))


class BackgroundJobs:
    def job(self,fn,args,success,*,business_event=None,on_failed=None,on_cancelled=None):
        if self.worker:return
        w=Worker(fn,args,self);self.worker=w;self.progress.setRange(0,0);self.update_controls()
        if business_event is not None:
            w.business_event.connect(business_event)
        if fn is batch_service.load:
            # Queued check-file signals may arrive after cancellation. Other task flows stay unchanged.
            def active():return self.worker is w and not w.cancel.is_set() and not self.closing
            w.status.connect(lambda message:self.status.setText(message) if active() else None)
            w.success.connect(lambda result:success(result) if active() else None)
            w.failed.connect(lambda message:self.failed(message) if active() else None)
            desk = getattr(self,'daily_desk',None)
            if desk is not None:
                w.file_checks.connect(lambda reports:desk.prepare.failed_checks(reports) if active() else None)
        else:
            w.status.connect(self.status.setText);w.success.connect(success)
            w.failed.connect(on_failed if on_failed is not None else self.failed)
        def rows(current,total):
            if self.worker is not w or self.closing:return
            self.progress.setRange(0,max(total,1) if total or current else 0);self.progress.setValue(current)
        w.row_progress.connect(rows)
        w.cancelled.connect(on_cancelled if on_cancelled is not None else lambda:
                            self.status.setText('操作已停止。分店导出时已完成文件会保留，请查看目标目录中的部分导出说明。'))
        w.finished.connect(self.job_finished);w.start()

    def job_finished(self):
        w=self.worker;self.worker=None
        if w:w.deleteLater()
        self.update_controls()
        if self.closing:self.close()

    def failed(self,message):
        self.status.setText('未完成：'+message)
        QMessageBox.warning(self,'操作未完成',message)

    def cancel_work(self):
        if self.worker:self.worker.cancel.set();self.status.setText('正在取消，当前读取步骤结束后返回…')

    def closeEvent(self,event):
        if self.worker:self.closing=True;self.cancel_work();event.ignore()
        else:event.accept()

