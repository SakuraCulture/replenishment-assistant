"""Shared component calls and cooperative close for AX business dialogs."""
from pathlib import Path
import sys
from PySide6.QtCore import QThread, Signal, QTimer
from PySide6.QtWidgets import QDialog, QMessageBox
from aoxiang_client import ProcessClient


def component_root():
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / 'components/aoxiang'


class Call(QThread):
    succeeded = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation

    def run(self):
        try:
            self.succeeded.emit(self.operation(self.progress.emit))
        except Exception as exc:
            from application_runtime import current
            runtime=current()
            if runtime:runtime.exception(type(exc),exc,exc.__traceback__,event='COMPONENT_THREAD_EXCEPTION',blocking=False)
            code = getattr(exc, 'code', '')
            self.failed.emit((code + '：' if code else '') + str(exc))


class ComponentDialog(QDialog):
    def init_client(self, host, client_factory, *, control_only=False):
        self.client_factory = client_factory
        manager = getattr(host, 'aoxiang_workflows', None)
        self._control_only = bool(manager and control_only and client_factory is manager.client_factory)
        self._session_ticket = manager.gate.request_foreground() if manager and not self._control_only else None
        if manager and client_factory is manager.client_factory:
            self.client = manager.session.lease(self._session_ticket, lambda: self._closing, control_only=self._control_only)
        else:
            self.client = client_factory(component_root(), self.folder / 'component-state')

    def run(self, operation, success):
        if self.worker:
            return
        worker = Call(operation, self)
        self.worker = worker
        self.update_buttons()
        worker.progress.connect(self.status.setText)
        worker.succeeded.connect(success)
        worker.failed.connect(self.failure)
        worker.finished.connect(self.task_finished)
        worker.start()

    def task_finished(self):
        previous, self.worker = self.worker, None
        previous.deleteLater()
        self.update_buttons()
        if self._closing:
            if self._close_done:
                ticket = getattr(self, '_session_ticket', None)
                if ticket:
                    ticket.release()
                self._can_close = True
                self._closing = False
                if getattr(self,'managed_background',False):
                    self.done(QDialog.DialogCode.Rejected)
                else:
                    self.close()
            else:
                QTimer.singleShot(600, self.finish_close)
        else:
            self.on_idle()

    def on_idle(self):
        pass

    def failure(self, text):
        from readable_ui import failure_message,failure
        self.status.setText('未完成：' + failure_message(text));self.status.setToolTip(text)
        if not self._closing:
            if getattr(self,'managed_background',False):
                context = getattr(self,'host',None) or self.parentWidget()
                if tasks := getattr(context,'production_tasks',None):
                    tasks.notice(self.windowTitle(), self.status.text())
                return
            failure(self, '翱象操作未完成', text)

    def ensure_client(self):
        from aoxiang_session import SessionLease
        if isinstance(self.client, SessionLease):
            if self.worker and not self.client.control_only:
                self.worker.progress.emit('正在复用共享连接；有后台动作时等待安全交接，不会重复连接或强杀上传。')
            self.client.start()
            self.started = True
            return
        ticket = getattr(self, '_session_ticket', None)
        if ticket is not None:
            if self.worker:
                self.worker.progress.emit('等待后台翱象任务安全交接；不会重复连接或强杀正在执行的动作。')
            ticket.wait(lambda: self._closing)
        if self.started and not self.client.running:
            self.client.close()
            self.client = self.client_factory(component_root(), self.folder / 'component-state')
            self.started = False
        if not self.started and getattr(self.client, '_process', None) is not None:
            if self.client.running:
                raise RuntimeError('现有组件仍在启动或等待退出，请先关闭本窗口再重新连接')
            self.client.close()
            self.client = self.client_factory(component_root(), self.folder / 'component-state')
        if not self.started:
            self.client.start()
            self.started = True

    def reject(self):
        self.close()

    def closeEvent(self, event):
        if self._can_close:
            event.accept()
            return
        event.ignore()
        if self.keep_work_open():
            self.hide()
            return
        self._closing = True
        self.poll.stop()
        self.status.setText('正在停止本窗口任务并安全交接；保留共享连接，不会关闭你的 Edge。')
        self.update_buttons()
        self.finish_close()

    def keep_work_open(self):
        return False

    def prepare_workbench_close(self):
        self.shutdown_view = True
        if not self._closing:
            self.close()

    def finish_close(self):
        if not self.worker:
            self.run(lambda _: self.client.close(timeout=.5), self.closed_result)

    def closed_result(self, done):
        self._close_done = bool(done)


def show_modal(host, dialog):
    manager = getattr(host, 'aoxiang_workflows', None)
    ticket = getattr(dialog, '_session_ticket', None)
    if manager and ticket is None and not getattr(dialog, '_control_only', False):
        ticket = manager.gate.request_foreground()
    dialog._session_ticket = ticket
    host._aoxiang_dialog = dialog
    try:
        dialog.exec()
    finally:
        if ticket:
            ticket.release()
        host._aoxiang_dialog = None
        dialog.deleteLater()
        requested = getattr(host, '_aoxiang_close_requested', False)
        if requested:
            host._aoxiang_close_requested = False
            QTimer.singleShot(0, host.close)
    return not requested
