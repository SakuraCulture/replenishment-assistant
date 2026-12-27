"""Thread workers and shared task lifecycle, with explicit host UI callbacks."""
import logging,threading
import performance_log
from diagnostics import task_failure
from PySide6.QtCore import Signal,QThread,Qt
from PySide6.QtWidgets import QMessageBox
import engine,batch_service
from export_progress import RowProgress
from runtime_support import ResourceWait

class Worker(QThread):
    activity=Signal(object)
    status=Signal(str);row_progress=Signal(int,int);success=Signal(object);failed=Signal(str);cancelled=Signal()
    commit_state=Signal(bool);business_event=Signal(object)
    waiting=Signal(bool)
    file_checks=Signal(object)
    def __init__(self,fn,args,parent):super().__init__(parent);self.fn=fn;self.args=args;self.cancel=threading.Event()
    def run(self):
        last=['准备操作']
        try:
            engine.checkpoint(self.cancel)
            with performance_log.begin(performance_log.callable_name(self.fn)) as metrics:
                def report(message):
                    last[0]=str(message)
                    metrics.progress(message)
                    if hasattr(message,'active'):self.commit_state.emit(message.active)
                    if hasattr(message,'business_event'):self.business_event.emit(message.business_event)
                    self.waiting.emit(isinstance(message,ResourceWait))
                    self.row_progress.emit(message.current,message.total) if isinstance(message,RowProgress) else self.row_progress.emit(0,0)
                    self.status.emit(last[0])
                from work_progress import listening
                with listening(self.activity.emit):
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


class CalculationProgress:
    """Track the next admission separately from stores already computing."""
    def __init__(self,total):
        self.total=total
        self.active=set()
        self.terminal={}
        self.hold=None

    def update(self,store,state,error):
        if state in ('排队中','等待内存'):
            self.hold=(store,error)
        else:
            if self.hold and self.hold[0]==store:
                self.hold=None
            if state=='计算中':
                self.active.add(store)
            elif state in ('已完成','计算失败','已停止'):
                self.active.discard(store)
                self.terminal[store]=state
        parts=[f'已完成 {sum(s=="已完成" for s in self.terminal.values())}/{self.total} 家']
        for name in ('计算失败','已停止'):
            count=sum(s==name for s in self.terminal.values())
            if count:parts.append(f'{name} {count} 家')
        if self.active:parts.append(f'计算中 {len(self.active)} 家')
        if self.hold:
            label='等待内存' if any(k in self.hold[1] for k in ('提交余量','物理内存','MiB')) else '等待资源'
            parts.append(f'{self.hold[0]} {label}，{self.hold[1]}')
        return bool(self.hold and not self.active),' · '.join(parts)


class BatchWorker(QThread):
    changed=Signal(str,str,object,str);failed=Signal(str)
    prepared=Signal(object);row_progress=Signal(int,int)
    status=Signal(str);waiting=Signal(bool)
    def __init__(self,loaded,jobs,profile,workers,parent):
        super().__init__(parent);self.loaded=loaded;self.jobs=jobs;self.profile=profile;self.workers=workers;self.cancel=threading.Event()
    def run(self):
        completed=set()
        try:
            engine.checkpoint(self.cancel)
            if getattr(self, 'prepare_jobs', None):
                self.prepare_jobs(self.jobs)
                self.prepared.emit(self.jobs)
            from contextlib import nullcontext
            journal=getattr(self,'journal',None)
            hold=journal.active(self.jobs,self.profile,self.cancel) if journal else nullcontext()
            with hold,performance_log.begin('calculation.batch') as metrics:
                progress=CalculationProgress(len(self.jobs))
                waiting=False
                def notify(store,state,result,error):
                    nonlocal waiting
                    if result is not None and journal:
                        ref=journal.result(store,result)
                        if journal.compact:
                            from manual_checkpoint import Completed
                            result=Completed.project(ref,result,journal.payload.get('new_focus'))
                    if state in ('已完成','计算失败','已停止'):
                        completed.add(store)
                    held,message=progress.update(store,state,error)
                    if state in ('已完成','计算失败','已停止'):
                        metrics.progress(RowProgress('门店计算'+state,len(progress.terminal),len(self.jobs)))
                    elif held:metrics.progress('门店计算等待内存')
                    else:metrics.progress('门店计算中')
                    self.row_progress.emit(len(progress.terminal),len(self.jobs))
                    if held!=waiting:
                        waiting=held
                        self.waiting.emit(held)
                    if not self.cancel.is_set():self.status.emit(message)
                    self.changed.emit(store,state,result,error)
                batch_service.run(self.loaded,self.jobs,self.profile,self.workers,notify,self.cancel,borrow_input=True,**({'journal':journal,'retain_results':False} if journal else {}))
        except engine.Cancelled:
            for store in self.jobs.keys()-completed:
                self.changed.emit(store,'已停止',None,'可按原计算输入继续')
        except Exception as exc:
            from diagnostics import failure
            self.failed.emit(failure(exc,stage='批次调度'))


class BackgroundJobs:
    def job(self,fn,args,success,*,business_event=None,on_failed=None,on_cancelled=None):
        if self.worker:return
        w=Worker(fn,args,self);self.worker=w;self.progress.setRange(0,0);self.update_controls()
        if business_event is not None:
            w.business_event.connect(business_event)
        from store_inputs import check as store_check
        check = fn in (batch_service.load, store_check)
        if check:
            # Only the GUI thread may acknowledge adoption. A finished read by
            # itself says nothing about scope, rejection, or the current draft.
            flow = getattr(self, 'production', None)
            w.production_flow = flow
            w.adoption = None
            def active():
                return (self.worker is w and not w.cancel.is_set() and not self.closing
                        and flow is getattr(self, 'production', None))
            def discard():
                w.adoption = ('CANCELLED', '已停止或作业已切换，未采用迟到结果')
                if on_cancelled and self.worker is w:
                    on_cancelled()
            def rejected(message):
                if not active():
                    return discard()
                w.adoption = ('FAILED', str(message))
                if on_failed:
                    on_failed(str(message))
                elif getattr(self, 'production_tasks', None):
                    self.status.setText('未完成：'+str(message))
                else:
                    self.failed(str(message))
            def checked(result):
                if not active():
                    return discard()
                try:
                    ack = success(result)
                    if isinstance(ack, tuple) and len(ack) == 2:
                        w.adoption = ack
                    elif getattr(self, 'loaded', None) and self.loaded.get('intake') is result.get('intake'):
                        errors = sum(bool(f.get('error')) for f in result['intake']['files'])
                        blocked = len(result.get('blocked', {}))
                        w.adoption = (('REVIEW', f'已识别 {len(result["stores"])} 家 · {errors} 份读取失败 · {blocked} 家冲突待核')
                                      if errors or blocked else ('COMPLETE', f'资料已采用 · {len(result["stores"])} 家'))
                    else:
                        w.adoption = ('REVIEW', '文件已读取，未采用。请回原作业核对门店范围和原件')
                except Exception as exc:
                    logging.exception('检查文件后应用资料失败')
                    rejected('采用资料失败：'+str(exc))
            def outcome(_):
                if w.adoption:
                    return w.adoption
                if w.cancel.is_set() or self.closing:
                    return 'CANCELLED', '检查已停止，未采用新资料'
                return 'REVIEW', '尚未收到工作台采用回执，请核对原作业'
            w.status.connect(lambda message:self.status.setText(message) if active() else None, Qt.ConnectionType.QueuedConnection)
            w.success.connect(checked, Qt.ConnectionType.QueuedConnection)
            w.failed.connect(rejected, Qt.ConnectionType.QueuedConnection)
            desk = getattr(self, 'daily_desk', None)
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
        w.finished.connect(self.job_finished)
        center=getattr(self,'production_tasks',None)
        if center:
            center.track(w, '检查门店补货资料' if check else '本轮补货资料处理',
                         outcome=outcome if check else None,
                         scope=f'{len(args[0])} 份文件' if check else self.job_day,
                         route=lambda:self.show_section(1), resources=('files',) if check else ())
        else:
            w.start()

    def job_finished(self):
        w=self.worker;self.worker=None
        if w:w.deleteLater()
        self.update_controls()
        if self.closing:self.close()

    def failed(self,message):
        self.status.setText('未完成：'+message)
        if self.worker and self.sender() is self.worker and getattr(self,'production_tasks',None):
            return
        QMessageBox.warning(self,'操作未完成',message)

    def cancel_work(self):
        if self.worker:self.worker.cancel.set();self.status.setText('正在取消，当前读取步骤结束后返回…')

    def closeEvent(self,event):
        if self.worker:self.closing=True;self.cancel_work();event.ignore()
        else:event.accept()

