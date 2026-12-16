"""One coalescing writer per open editor. The SQL revision check arbitrates other windows."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

from PySide6.QtCore import QObject, QTimer, QEventLoop, QDateTime, Signal, Slot

from strategy_job import save_job, view_stamp


class Autosave(QObject):
    completed=Signal(object)

    def __init__(self,editor):
        super().__init__(editor)
        self.editor=editor
        self.timer=QTimer(self)
        self.timer.setInterval(520)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.launch)
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='strategy-autosave')
        self.future=None
        self.generation=0
        self.written=0
        self.written_view=None
        self.failed=''
        self.stamp=''
        self.closed=False
        self.draining=False
        self.completed.connect(self.finish)

    def message(self,text):
        self.editor.auto_note.update_text(text)

    def changed(self):
        if self.closed or self.editor.closed or self.draining or self.editor.busy:
            return
        j=self.editor.j
        if not (j.rows or j.stores or j.skus or j.reason or j.name or j.source or j.disk or j.start or j.end):
            return
        self.generation+=1
        self.message('草稿待自动保存 · 尚未生效')
        self.timer.start()

    def launch(self):
        if self.closed or self.future or self.written==self.generation:
            return
        self.timer.stop()
        self.pending=self.generation
        if self.failed or not self.editor.retry_auto.isHidden():
            self.failed=''
            self.editor.retry_auto.hide()
            self.editor.buttons()
        self.message('正在自动保存草稿…')
        snapshot=self.editor.capture()
        self.saving_view=view_stamp(snapshot)
        self.future=self.pool.submit(save_job,self.editor.owner.repo,snapshot,written=self.written_view)
        self.future.add_done_callback(self.completed.emit)

    @Slot(object)
    def finish(self,future):
        if future is not self.future or self.closed:
            return
        self.future=None
        try:
            self.editor.j.disk=future.result()
        except Exception as exc:
            self.failed=str(exc) or '写入未完成'
            self.timer.stop()
            self.message('自动保存失败 · '+self.failed)
            self.editor.retry_auto.show()
            self.editor.problem('草稿尚未保存，请重试或返回核对。'+self.failed)
            return
        self.failed=''
        self.editor.retry_auto.hide()
        self.written=self.pending
        self.written_view=self.saving_view
        self.stamp=QDateTime.currentDateTime().toString('HH:mm:ss')
        if self.written==self.generation:
            self.message('草稿已自动保存 '+self.stamp+' · 未生效')
        elif not self.draining:
            self.message('新修改待保存 · 上次成功 '+self.stamp)
            if not self.timer.isActive():
                self.timer.start()

    def drain(self, *, flush=True):
        """Wait only for this job's in-flight write, never for its model simulation."""
        if self.draining:
            return False
        self.timer.stop()
        self.draining=True
        try:
            # Retrying an unsuccessful write is safe: persist() compares the exact disk version.
            if flush:
                self.failed=''
            while self.future or (flush and not self.failed and self.written!=self.generation):
                if not self.future:
                    self.launch()
                future=self.future
                if future is None:
                    continue
                end=monotonic()+.035
                while not future.done():
                    if monotonic()>=end:
                        QEventLoop().processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents,12)
                        end=monotonic()+.035
                    from concurrent.futures import wait
                    wait([future],timeout=.01)
                self.finish(future)
            return not flush or not self.failed
        finally:
            self.draining=False

    def close(self):
        self.closed=True
        self.timer.stop()
        self.pool.shutdown(wait=False)
