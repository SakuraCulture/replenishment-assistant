"""Application-lifetime queue owner and business-facing batch status. No model changes."""
import time
import sqlite3
import logging
import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, QTimer, Qt, QSignalBlocker, QEvent
from PySide6.QtWidgets import QApplication, QPlainTextEdit
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QComboBox, QLabel, QProgressBar,
                             QTableWidget, QTableWidgetItem, QMessageBox, QSpinBox, QLineEdit, QPushButton, QCheckBox, QToolButton, QMenu)
from ui_controls import button, label
from aoxiang_session import SessionGate, SessionOwner
from aoxiang_workflows import Workflows, DONE_ITEM
from aoxiang_workflow_runner import Runner
from aoxiang_client import ProcessClient
from aoxiang_ui_common import ComponentDialog, Call, component_root, show_modal
from runtime_support import Cancelled
from upload_presentation import capture, LIVE

KINDS = {'prepare': '采购预览', 'upload': '采购上传与核对', 'receipt': '收货同步'}
from aoxiang_purchase_messages import business_note
from aoxiang_workflow_state import upload_phase, upload_totals
from aoxiang_workflow_state import (can_end_local, local_preparation, summary as task_summary, counts, recoverable,
                                   automatic_purchase_wait, original_pending)
from aoxiang_purchase_messages import (waiting, item_message, voided, void_review, PAYMENT_PREPARATION_CODES,
                                       import_failure, template_refresh_needed)
from aoxiang_batch_confirm import confirm_items, confirm_rebuild
STATES = {'QUEUED': '排队', 'RUNNING': '正在处理', 'YIELDED': '等待人工操作结束', 'PAUSED': '已停止，可继续原任务',
          'FAILED': '批次未完成', 'READY': '预览已完成', 'COMPLETED': '完成', 'COMPLETED_WITH_ERRORS': '已处理，有待核项', 'CANCELLED': '剩余任务已取消',
          'PENDING': '未处理', 'ACCEPTED':'平台处理中，未重传', 'PREPARED': '预览就绪，未上传', 'BOUND': '已关联采购单', 'OBSERVED': '已观察，尚未完成', 'SYNCED': '正式实收已保存', 'VOIDED':'平台已作废，常规同步已停止', 'REVIEW': '待核，可继续核对或重建', 'SKIPPED': '本项已结束／跳过'}


def database_busy(exc):
    return isinstance(exc,sqlite3.OperationalError) and (getattr(exc,'sqlite_errorcode',0)&255 in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or str(exc).lower() in ('database is locked','database table is locked','database schema is locked'))


class QueueWorker(QThread):
    progress = Signal(str)
    activity = Signal(object)
    def __init__(self, manager, job, token):
        super().__init__(manager)
        self.manager, self.job, self.token = manager, job, token
        self.outcome = None

    def run(self):
        m = self.manager
        client = None;runner=None
        try:
            if self.token.is_set():
                raise Cancelled('任务尚未开始，已请求停止')
            client = m.session.lease()
            client.start()
            runner=Runner(m.store, client, component_root(), m.host.work_repository.path, cancel=self.token, progress=self.progress.emit)
            from work_progress import listening
            with listening(self.activity.emit):
                self.outcome = runner.run(self.job['id'])
        except Exception as exc:
            resume = isinstance(exc,Cancelled) and not m.explicit_stop and (m.gate.yielding or
                     m.close_requested and (self.job['kind']=='receipt' or
                     self.job.get('daily_preview') and self.job['kind']=='prepare'))
            state = 'YIELDED' if resume else 'PAUSED'
            try:
                reconnect=(self.job['kind']=='receipt' and not m.explicit_stop and
                           getattr(exc,'code',None) in ('DISPATCH_UNKNOWN','RESPONSE_UNKNOWN') and
                           self.job.get('lost_receipts',0)<2)
                follow=({'lost_receipts':self.job.get('lost_receipts',0)+1,'next_poll_at':m.store.clock()+3}
                        if reconnect else {})
                self.outcome = m.store.update(self.job['id'], execution_token=getattr(runner,'execution_token',None),
                               state='YIELDED' if reconnect else state,stop_requested=bool(m.explicit_stop),
                               message='上次回执未收到，先查原采购及已登记结果' if reconnect else str(exc),**follow)
            except Exception as failed:
                self.progress.emit('队列状态保存失败，请保留原记录：' + str(failed))
        finally:
            # Keep the gate until all asynchronous platform actions have settled.
            while client is not None and not client.close(timeout=.5):
                self.progress.emit('等待当前翱象动作安全结束；不会强杀正在提交的任务。')
                time.sleep(.2)
            m.gate.release_background(self.token)


class Manager(QObject):
    changed = Signal()
    purchase_links_changed = Signal()
    receipt_progress = Signal(object)
    resume_previews = Signal(object)
    def __init__(self, host, *, client_factory=ProcessClient):
        super().__init__(host)
        self.host, self.client_factory = host, client_factory
        self.store = Workflows(Path(host.repository.folder) / 'aoxiang',business_path=host.work_repository.path)
        self.order_signature=None
        self.gate = SessionGate()
        from ax_connection import trace
        self.session = SessionOwner(lambda: self.client_factory(component_root(), self.store.folder / 'component-state'),
                                    lambda code:trace(self.store.folder,code))
        self.session_closer = self.queue_reader = None
        self.worker = self.token = None
        self.live_uploads = {}
        self.authorized_previews = {}
        self.upload_dirty = False
        self.stopping = self.explicit_stop = self.close_requested = False
        self.message = '翱象队列空闲'
        self.check_handoffs = True
        self.check_receipt_backlog = True
        self.resume_previews.connect(self.resume_payments)
        self.owner = None
        self.maintenance_depth=0
        self.queue_error=''
        self.busy=False
        self.recovering=True
        try:
            self.store.folder.mkdir(parents=True, exist_ok=True)
            self.owner = sqlite3.connect(self.store.folder / 'scheduler.lock.sqlite3', timeout=0)
            self.owner.execute('CREATE TABLE IF NOT EXISTS owner_lock(id INTEGER PRIMARY KEY)')
            self.owner.execute('BEGIN IMMEDIATE')
        except Exception as exc:
            if self.owner:self.owner.close()
            self.owner = None;self.stopping = True
            self.queue_error='后台调度权被另一实例占用' if database_busy(exc) else '后台调度锁初始化失败：'+str(exc)
            self.message=self.queue_error+'；其他实例退出后可点击“重新检查后台”。'
            logging.warning('翱象调度锁初始化失败: %s',self.store.folder,exc_info=True)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        if self.owner:
            try:self.store.recover(timeout=0);self.recovering=False
            except Exception as exc:
                if database_busy(exc):
                    self.busy=True;self.message='后台队列库暂时繁忙，2秒后重新检查原状态'
                else:
                    self.stopping=True;self.queue_error=str(exc);self.message='后台队列恢复失败：'+str(exc)
                    logging.exception('翱象队列启动恢复失败: %s',self.store.path)
        # Embedded/test hosts can destroy an idle window without sending closeEvent.
        host.destroyed.connect(self.shutdown)

    def status(self, text):
        self.message = text
        self.changed.emit()

    def registered_upload(self, job):
        """Switch away from the preview only after local authorization committed."""
        if job.get('kind')!='upload' or not job.get('prepared_id'):
            return
        try:
            self.authorized_previews[job['id']] = {(job['prepared_id'],i['key']) for i in job['items']}
            update = capture(job)
            if update and job['state'] in LIVE:
                self.live_uploads[job['id']] = update
            else:
                self.live_uploads.pop(job['id'],None)
            self.paint_upload(refresh_home=True)
        except Exception:
            logging.exception('未能更新本批授权提示，原上传任务已保留')

    def retire_upload(self,ident):
        """An explicit local stop or supersession invalidates a queued display."""
        if self.live_uploads.pop(ident,None) is None:
            return
        try:
            self.purchase_links_changed.emit()
            console=getattr(self.host,'home_console',None)
            if console:
                console.read_metadata()
        except Exception:
            logging.exception('原上传状态已变，清单显示待刷新')

    def committed_upload(self, event):
        update=event.get('upload')
        if not update or self.sender() is not self.worker:
            return
        last=self.live_uploads.get(update.ident)
        if not last or update.sequence<=last.sequence:
            return
        self.live_uploads[update.ident]=update
        if not self.upload_dirty and last.lines!=update.lines:
            self.upload_dirty=True
            QTimer.singleShot(90,self,self.paint_upload)

    def paint_upload(self, refresh_home=False):
        self.upload_dirty=False
        if self.host.closing:
            return
        try:
            console=getattr(self.host,'home_console',None)
            if refresh_home and console:
                console.refresh_decisions()
            page=getattr(getattr(self.host,'fulfillment',None),'current',None)
            bridge=getattr(page,'layout_bridge',None)
            if bridge and page.isVisible():
                bridge.paint_upload()
        except Exception:
            logging.exception('原上传进度未能在清单显示，仍可查看原批次')

    def can_dispatch(self):
        return not (self.owner is None or self.worker or self.stopping or self.maintenance_depth
                    or self.gate.yielding or getattr(self.host, 'closing', False)
                    or getattr(self.host, '_data_location_preparing', False))

    def resume_payments(self, batches):
        if self.host.closing or self.stopping:
            self.check_handoffs = True
            return
        for heads in batches:
            from jst_fulfillment_ui import follow_saved_payment
            follow_saved_payment(self.host, heads)
            queue_preview_after_payment(self.host, heads)

    def scan_queue(self, _=None):
        try:
            if self.recovering:
                self.store.recover(timeout=0)
                self.recovering = False
            self.reconcile_orders()
            if self.check_handoffs and getattr(self.host, 'production_tasks', None):
                from daily_purchase_continuity import pending
                try:
                    batches = pending(self.store.business_path)
                    self.check_handoffs = False
                    if batches:
                        self.resume_previews.emit(batches)
                except Exception as exc:
                    if not database_busy(exc):
                        self.check_handoffs = False
                        logging.exception('已付款接续待核，采购和实收原队列继续运行')
            if getattr(self,'check_receipt_backlog',False):
                try:
                    self.store.recover_receipt_backlog(timeout=0)
                    self.check_receipt_backlog=False
                except Exception as exc:
                    if not database_busy(exc):
                        self.check_receipt_backlog=False
                        logging.exception('历史采购核对暂未排入，保留原单和原队列')
            self.store.enqueue_due(timeout=0)
            return self.store.next_queued(timeout=0), None
        except Exception as exc:
            return None, exc

    def tick(self):
        if not self.can_dispatch() or self.queue_reader:
            return
        if not getattr(self.host, 'production_tasks', None):
            self.dispatch_queue(self.scan_queue())
            return
        reader = self.queue_reader = Call(self.scan_queue, self)
        reader.succeeded.connect(self.dispatch_queue)
        reader.finished.connect(self.finish_queue_read)
        reader.start()

    def finish_queue_read(self):
        reader, self.queue_reader = self.queue_reader, None
        reader.deleteLater()
        if self.close_requested:
            QTimer.singleShot(0, self.host, self.host.close)

    def dispatch_queue(self, result):
        if not self.can_dispatch():
            return
        job, error = result
        try:
            if error:
                raise error
            if self.busy:
                self.busy=False;self.status('数据库已恢复可用，后台队列继续检查原任务')
            if not job:
                text='当前没有正在执行或可立即开始的任务；自动核对及待处理项可在批次作业中查看'
                if self.message!=text:self.status(text)
                return
            token = self.gate.claim_background()
            if token is None:
                return
            self.explicit_stop = False
            self.token = token
            self.worker = QueueWorker(self, job, token)
            self.worker.progress.connect(self.status)
            if job['kind']=='upload':
                self.registered_upload(job)
                self.worker.activity.connect(self.committed_upload,Qt.ConnectionType.QueuedConnection)
            if strip:=getattr(self.host,'work_strip',None):
                try:
                    strip.watch_ax(self,self.worker,job)
                except Exception:
                    logging.exception('进度栏无法显示该任务，仍可查看原批次作业')
            self.worker.finished.connect(self.finished)
            self.status(KINDS[job['kind']] + ' · 正在开始本批作业')
            self.worker.start()
        except Exception as exc:
            if database_busy(exc):
                if not self.busy:logging.warning('翱象队列数据库繁忙，将重查原任务: %s',self.store.path,exc_info=True)
                self.busy=True
                self.status('数据库正被其他操作使用，2秒后自动重新检查；原任务保留，不重复提交')
                return
            self.stopping = True
            self.queue_error=str(exc)
            logging.exception('翱象队列故障: %s',self.store.path)
            self.status('翱象队列停止，原记录保留：' + str(exc))

    def retry_queue(self):
        if self.close_requested or getattr(self.host,'closing',False) or self.maintenance_depth:return
        if self.worker or self.queue_reader:self.status('当前任务尚在运行，请等待安全结束');return
        try:
            if self.owner is None:
                owner=sqlite3.connect(self.store.folder/'scheduler.lock.sqlite3',timeout=0)
                try:
                    owner.execute('CREATE TABLE IF NOT EXISTS owner_lock(id INTEGER PRIMARY KEY)');owner.execute('BEGIN IMMEDIATE')
                except Exception:owner.close();raise
                self.owner=owner
            self.stopping=False;self.queue_error='';self.recovering=True
            self.status('正在重新检查后台及原任务状态…');self.tick()
        except Exception as exc:
            self.queue_error='后台调度权仍被另一实例占用' if database_busy(exc) else str(exc)
            self.status(self.queue_error+'；未启动新任务')

    @contextmanager
    def maintenance(self):
        self.ensure_owner(for_maintenance=True)
        if self.worker:
            raise ValueError('原作业尚未安全退出，请等当前任务完成后再维护本地数据')
        if self.queue_reader or self.gate.yielding:
            raise ValueError('原作业尚未完成本次安全检查，请稍后重试')
        self.maintenance_depth+=1
        previous=self.message
        self.status('正在维护本地数据，后台轮询暂缓；结束后自动恢复检查')
        try:yield
        finally:
            self.maintenance_depth-=1
            self.status(previous)
            if not self.maintenance_depth and not self.close_requested:QTimer.singleShot(0,self.tick)

    def finished(self):
        previous, self.worker = self.worker, None
        self.token = None
        outcome = previous.outcome or {}
        if previous.job['kind']=='upload':
            if outcome.get('state') in LIVE:
                self.registered_upload(outcome)
            else:
                self.live_uploads.pop(previous.job['id'],None)
        if previous.job['kind']=='receipt':
            self.receipt_progress.emit(tuple(i['key'] for i in previous.job['items']))
        if previous.job['kind'] in ('upload', 'receipt'):
            self.purchase_links_changed.emit()
        if strip:=getattr(self.host,'work_strip',None):
            try:
                strip.finish_ax(previous.job['id'],outcome)
            except Exception:
                logging.exception('进度栏未能同步结果，请查看原批次')
        previous.deleteLater()
        continuing = outcome.get('state') == 'QUEUED'
        if previous.job.get('daily_preview') and not continuing and not self.host.closing:
            # A read started before the payment version check may have finished
            # during preview. Refresh both sides of the home decision.
            if tasks := getattr(self.host,'home_tasks',None):
                tasks.invalidate()
        self.status(outcome['message'] if continuing else '本轮翱象作业已安全结束；可在队列查看逐单结果')
        center = getattr(self.host, 'production_tasks', None)
        if center and not continuing:
            center.notice(KINDS[previous.job['kind']], '本批已结束，可从后台作业中心查看原批次、成功范围及待处理项')
        if console := getattr(self.host, 'home_console', None):
            console.read_metadata()
        if self.close_requested:
            QTimer.singleShot(0, self.host.close)

    def stop(self, expected_id=None):
        if expected_id and (not self.worker or self.worker.job['id'] != expected_id):
            return
        self.explicit_stop = True
        if self.token:
            self.token.set()
            if self.worker and self.worker.job['kind']=='receipt':
                try:self.store.request_receipt_stop(self.worker.job['id'])
                except Exception:logging.exception('停止请求将由当前收货任务在安全退出时确认')
            self.status('已请求停止剩余动作，等待当前动作安全结束；已建单不会撤销')

    def prepare_close(self):
        self.stopping = True
        self.close_requested = True
        if self.token and self.worker and (self.worker.job['kind']=='receipt' or
                                         self.worker.job.get('daily_preview') and self.worker.job['kind']=='prepare'):
            self.token.set()
        else:
            self.stop()
        if self.worker is not None or self.session_closer is not None or self.queue_reader is not None:
            return False
        if self.session.client is None:
            return True
        task = Call(lambda _: self.session.close(timeout=.5), self)
        self.session_closer = task
        failed=[False]
        def failure(text):
            failed[0]=True
            from migration_status import shutdown_failed
            if shutdown_failed(self.host,RuntimeError(text)):self.close_requested=False
            else:self.status('共享连接尚未退出：' + text)
        task.failed.connect(failure)
        def finished():
            self.session_closer = None
            task.deleteLater()
            if self.close_requested and not failed[0]:
                QTimer.singleShot(200,self.host,self.host.close)
        task.finished.connect(finished)
        task.start()
        return False

    def resume_after_cancelled_close(self):
        self.stopping = self.owner is None or bool(self.queue_error)
        self.close_requested = False

    def shutdown(self):
        if getattr(self,'_shutdown_done',False):return
        self.timer.stop()
        # Normal application close has already drained this off the GUI thread.
        if self.session.client is not None and self.worker is None and self.session_closer is None:
            if not self.session.close(timeout=.5):raise RuntimeError('翱象连接仍在安全退出，迁入未执行')
        if self.owner:
            self.owner.rollback();self.owner.close();self.owner=None
        self._shutdown_done=True

    def reconcile_orders(self):
        if self.owner is None or self.worker or self.maintenance_depth:return
        path=Path(self.host.work_repository.path)
        paths=[path,Path(str(path)+'-wal')]
        signature=tuple((p.stat().st_size,p.stat().st_mtime_ns) if p.exists() else None for p in paths)
        if signature!=self.order_signature:
            self.store.reconcile_deleted();self.store.retire_receipt_sources();self.order_signature=signature

    def open_queue(self, id=None, *, guided=False):
        center = getattr(self.host, 'production_tasks', None)
        if center:
            # A queue can switch batches or advance from preview to upload. Its
            # original view key is not evidence of the batch now on screen.
            key = ('ax-workflow', id)
            if id:
                for token, view in center.views.items():
                    if isinstance(view, QueueDialog) and view.id == id:
                        view.refresh()
                        return center.show_view(token, lambda: view)
                if key in center.views:
                    key = (*key, object())
            return center.show_view(key, lambda: QueueDialog(self.host, self, id, guided=guided))
        self.reconcile_orders()
        dialog = QueueDialog(self.host, self, id, guided=guided)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def ensure_owner(self, *, for_maintenance=False):
        if self.close_requested or getattr(self.host,'closing',False):raise ValueError('程序正在安全关闭，请等待关闭完成后重新打开')
        if self.owner is None:raise ValueError('本窗口未持有后台调度权：'+(self.queue_error or '锁已释放')+'。请在首页点击“重新检查后台”')
        if not for_maintenance and self.stopping:raise ValueError('后台队列已停止：'+self.queue_error+'。请在首页点击“重新检查后台”')


class _BatchMessage(QPlainTextEdit):
    """Reserve two lines even for short messages. Long messages scroll locally."""
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setFrameShape(self.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet('QPlainTextEdit {background:transparent; padding:0;}')
        self.document().setDocumentMargin(1)
        self.ensurePolished()
        self.setFixedHeight(2 * self.fontMetrics().lineSpacing() + 6)

    def text(self):
        return self.toPlainText()

    def setText(self, message):
        if message != self.text():
            self.setPlainText(message)


class _BatchTable(QTableWidget):
    """An action can be replaced or filtered out between two native mouse presses."""
    _last_action = None

    def setCellWidget(self, row, column, widget):
        if widget is not None and column == 8:
            # A mouse press must not focus/auto-scroll to a clipped cell.
            # Keyboard users can still tab to the action.
            widget.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            widget.installEventFilter(self)
        super().setCellWidget(row, column, widget)

    def eventFilter(self, watched, event):
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            pos = event.globalPosition().toPoint()
            now = time.monotonic()
            if self._last_action:
                last, point = self._last_action
                delta = pos - point
                if ((now - last) * 1000 <= QApplication.doubleClickInterval()
                        and max(abs(delta.x()), abs(delta.y())) <= QApplication.styleHints().mouseDoubleClickDistance()):
                    event.accept()
                    return True
            if isinstance(watched, QPushButton) and watched.isEnabled():
                self._last_action = (now, pos)
            else:
                self._last_action = None
        return super().eventFilter(watched, event)


class QueueDialog(QDialog):
    WAITING_NOTE='已确认更新预览，等后台检查结束后自动继续。更改勾选或关闭窗口会取消等待。'

    def __init__(self, parent, manager, id=None, *, guided=False):
        super().__init__(parent)
        self.manager, self.id, self.current = manager, id, None
        self.pending_rebuild = None
        self.reviewing = False
        self.closed_review = False
        self.inherited_preview = id if guided else None
        self.guided_id = self.inherited_preview
        self.authorizing = False
        self.authorized_keys = set()
        self.upload_available = False
        self.setWindowTitle('翱象批次作业 · 按门店和仓查看')
        v = QVBoxLayout(self)
        v.addWidget(label('采购批次与原单核对', 'section'))
        self.jobs = QComboBox()
        self.jobs.currentIndexChanged.connect(self.selected)
        v.addWidget(self.jobs)
        self.summary = _BatchMessage()
        v.addWidget(self.summary)
        self.authorization = label('', 'muted')
        self.authorization.setWordWrap(True)
        v.addWidget(self.authorization)
        self.follow_receipts = QCheckBox('关联采购单后自动查询实收（工作台运行期间每小时一次，仅同步平台已核实的结果）')
        self.follow_receipts.setToolTip('不代门店收货。可在本批收货同步中暂停，差异仍需人工核对。')
        self.follow_receipts.setChecked(True)
        self.follow_receipts.hide()
        v.addWidget(self.follow_receipts)
        selection = QHBoxLayout()
        self.select_all_btn = button('勾选本批可选项', lambda: self.set_batch_checks(True))
        self.clear_checks_btn = button('清空勾选', lambda: self.set_batch_checks(False))
        self.selection_count = label('已勾选 0 单', 'muted')
        for widget in (self.select_all_btn, self.clear_checks_btn, self.selection_count):
            selection.addWidget(widget)
        selection.addWidget(label('点行查看，勾选办理','muted'))
        selection.addStretch()
        v.addLayout(selection)
        self.table = _BatchTable(0, 13)
        self.table.setHorizontalHeaderLabels(['选择', '门店', '仓', '补货单号', '本项状态',
                                               '数量', '平台采购单', '提示', '单项操作',
                                               '采购金额', '金额差额', '款数', '原付款金额'])
        header = self.table.horizontalHeader()
        for visual, logical in enumerate((0,1,2,11,5,9,10,4,6,8,12,3,7)):
            header.moveSection(header.visualIndex(logical), visual)
        for column,width in enumerate((52,155,66,178,145,68,126,225,150,104,94,55,104)):
            self.table.setColumnWidth(column,width)
        self.table.setColumnWidth(6, max(200,self.table.fontMetrics().horizontalAdvance('PO'+'8'*18)+22))
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self.toggle_batch_header)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(lambda *_:self.details())
        self.table.itemChanged.connect(self.check_controls)
        from joined_filter_ui import table_subset
        from joined_filter import Field
        self.joined=table_subset('orders.ax.queue',self,v,self.table,self.filter_items,skip=(0,8),
                                 mapping={6:Field('po','平台采购单','code')},
                                 scope='按仓单 · 上传仅含可见勾选 · 继续整批仍按原任务')
        v.addWidget(self.table, 1)
        self.row_hint = _BatchMessage()
        self.row_hint.setVisible(False)
        v.addWidget(self.row_hint)
        row = QHBoxLayout()
        self.preview_btn = button('查看采购预览', self.details)
        row.addWidget(self.preview_btn)
        self.reason_btn = button('查看原因与下一步', self.failure_reason)
        row.addWidget(self.reason_btn)
        self.manual_btn = button('人工处理', self.manual_purchase)
        row.addWidget(self.manual_btn)
        self.table.currentCellChanged.connect(self.detail_controls)
        row.addStretch()
        self.evidence = QPushButton('平台标识及依据')
        self.evidence.setCheckable(True)
        self.evidence.toggled.connect(self.show_evidence)
        self.show_evidence()
        row.addWidget(self.evidence)
        tools = QToolButton(self)
        tools.setText('更多操作')
        tools.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(tools)
        tools.setMenu(menu)
        self.selected_btn = menu.addAction('仅执行勾选项', self.execute_selected)
        self.retry_btn = menu.addAction('重跑全部失败项', self.retry_all)
        self.resume_btn = menu.addAction('继续本批原未完任务', self.resume)
        self.cancel_btn = menu.addAction('取消本批未开始的剩余任务', self.cancel)
        menu.addSeparator()
        self.new_batch_btn = menu.addAction('结束本批并新建', self.finish_new)
        self.end_local_btn = menu.addAction('结束所选本地准备', self.end_local)
        self.delete_local_btn = menu.addAction('删除勾选本地任务', self.delete_local)
        row.addWidget(tools)
        v.addLayout(row)

        self.upload_policy = label('按勾选顺序连续提交 · 已受理任务并行处理 · 无本地数量上限', 'muted')
        self.upload_policy.setObjectName('uploadConcurrencyPolicy')
        self.upload_policy.setToolTip('共享浏览器页面统一调度，按原采购任务核对结果。')
        v.addWidget(self.upload_policy)
        commands = QHBoxLayout()
        self.receipt_btn=button('本批收货同步',self.open_receipts)
        commands.addWidget(self.receipt_btn)
        self.rebuild_btn = button('更新所选采购预览', self.rebuild_selected)
        self.rebuild_btn.setToolTip('先核对原采购与当前付款。更新预览不上传，已受理或结果未明的采购保留在原批次。')
        commands.addWidget(self.rebuild_btn)
        self.recover_btn = button('恢复并继续原任务', self.recover_original)
        commands.addWidget(self.recover_btn)
        self.stop_btn = button('停止本批剩余动作', lambda: manager.stop(self.id))
        commands.addWidget(self.stop_btn)
        commands.addStretch()
        self.upload_btn = button('确认创建待提交采购单', self.upload, True)
        commands.addWidget(self.upload_btn)
        close_btn = QPushButton('收起')
        # The stop action appears only while a worker owns this batch.
        close_btn.setMinimumHeight(max(self.stop_btn.minimumHeight(), self.stop_btn.sizeHint().height()))
        close_btn.setToolTip('收起窗口后，已排队作业仍会继续。')
        close_btn.setShortcut('Alt+H')
        close_btn.setAccessibleName('收起 Alt+H，保持补货助手运行')
        close_btn.clicked.connect(self.accept)
        commands.addWidget(close_btn)
        v.addLayout(commands)
        self.bar = QProgressBar();v.addWidget(self.bar)
        self.note = _BatchMessage()
        v.addWidget(self.note)
        from table_readability import fit_window
        fit_window(self,1160,720)
        self.timer = QTimer(self);self.timer.setInterval(1000);self.timer.timeout.connect(self.refresh);self.timer.start()
        self.check_controls()
        self.refresh()

    def show_evidence(self):
        show = self.evidence.isChecked()
        for column in (12, 3, 7):
            self.table.setColumnHidden(column, not show)
        bound = self.current and any(self.purchase_number(item) for item in self.current['items'])
        self.table.setColumnHidden(6, not (show or bound or (self.current and self.current['kind']=='upload')))

    @staticmethod
    def purchase_number(item):
        return ((item.get('result') or {}).get('binding') or {}).get('orderId') or item.get('order_id')

    def filter_items(self):
        self.joined.restrict(list(range(self.table.rowCount())))
        self.detail_controls()
        self.check_controls()

    def checked_rows(self):
        if not self.current or self.current['id'] != self.id:
            return []
        return [n for n in range(len(self.current['items']))
                if not self.table.isRowHidden(n) and (cell := self.table.item(n, 0)) is not None
                and cell.flags() & Qt.ItemFlag.ItemIsUserCheckable and cell.checkState() == Qt.CheckState.Checked]

    def toggle_batch_header(self, column):
        if column == 0:
            if self.select_all_btn.isEnabled():
                self.set_batch_checks(True)
            elif self.clear_checks_btn.isEnabled():
                self.set_batch_checks(False)

    def set_batch_checks(self, checked):
        self.cancel_rebuild_wait()
        self.inherited_preview = None
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if not self.table.isRowHidden(row) and item is not None and (not checked or item.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                    item.setCheckState(state)
        self.check_controls()

    def check_controls(self, changed=None):
        if changed is not None:
            if changed.column() != 0:
                return
            self.cancel_rebuild_wait()
            self.inherited_preview = None
        selected = available = 0
        if self.current:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if not self.table.isRowHidden(row) and item is not None and item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    available += 1
                    selected += item.checkState() == Qt.CheckState.Checked
        self.select_all_btn.setEnabled(selected < available)
        self.clear_checks_btn.setEnabled(selected > 0)
        outside=sum(self.table.isRowHidden(i) and bool((cell:=self.table.item(i,0))) and
                    cell.checkState()==Qt.CheckState.Checked for i in range(self.table.rowCount()))
        self.selection_count.setText(f'已勾选 {selected} 单'+(f' · 筛选外保留 {outside} 单' if outside else ''))
        self.receipt_btn.setToolTip('只在勾选范围内选择采购单，再确认同步。' if selected else
                                    '未勾选时列出本批可见仓单，需在下一步勾选并确认同步。')
        self.recover_btn.setText('恢复勾选的原任务' if selected or self.joined.plan else '恢复本批未完任务')
        header = self.table.horizontalHeaderItem(0)
        header.setText('全选' if selected < available else '清空' if selected else '选择')
        header.setToolTip('点击勾选本批所有可选项，包含滚动区域之外的订单；全选后再次点击清空。')
        self.update_authorization()

    def is_upload_ready(self, item):
        return (item['state'] == 'PREPARED' and item.get('package') and not item.get('rebuild_to')
                and not item.get('source_deleted') and item['key'] not in self.authorized_keys)

    def checked_uploads(self):
        if not self.current or self.current['kind'] != 'prepare':
            return []
        return [n for n in self.checked_rows() if self.is_upload_ready(self.current['items'][n])]

    def update_authorization(self):
        positions = self.checked_uploads()
        available = self.upload_available and not self.authorizing
        self.upload_btn.setEnabled(bool(available and positions))
        self.upload_btn.setToolTip('确认后登记当前勾选范围并创建待提交采购单。' if available and positions else
                                     '等待原作业就绪，或勾选通过核对且未授权的采购预览。')
        self.authorization.setVisible(bool(self.current and self.current['kind'] == 'prepare'))
        self.follow_receipts.setVisible(bool(self.current and self.current['kind']=='prepare'
                                              and self.current.get('daily_preview') and positions))
        self.follow_receipts.setEnabled(not self.authorizing)
        if not self.current or self.current['kind'] != 'prepare':
            return
        items = [self.current['items'][n].get('summary') or {} for n in positions]
        amount = sum((Decimal(i.get('amount') or 0) for i in items), Decimal(0))
        payment = sum((Decimal(i.get('payment_amount', i.get('amount')) or 0) for i in items), Decimal(0))
        quantity = sum((Decimal(i.get('quantity') or 0) for i in items), Decimal(0))
        originals = sum(bool(i.get('order_id') or i.get('key') in self.authorized_keys) for i in self.current['items'])
        pending = sum(i['state'] in ('FAILED','REVIEW') for i in self.current['items'])
        if originals==len(self.current['items']) and originals:
            self.authorization.setText(f'共 {originals} 张，均已有上传记录或原采购。请查看原单进度，无需再次确认创建。')
            return
        self.authorization.setText(f'本次勾选可确认 {len(items)} 张 · 已授权或有原单 {originals} 张 · 待核 {pending} 张\n'
                                   f'数量 {quantity:,f} · 采购 ¥{amount:,.2f} · 原付款 ¥{payment:,.2f} · 舍入差额 ¥{amount-payment:+,.2f}')

    def view_upload(self, source, key):
        if self.id != source or not self.current or self.current['id'] != source:
            self.note.setText('已切换预览，请从当前仓单进入原上传批次。')
            return
        try:
            upload=self.manager.store.original_upload(source,key)
            self.manager.open_queue(upload)
        except Exception as exc:
            self.note.setText('未切换批次。'+str(exc))

    def view_rebuild(self, source, key, target):
        """Follow a durable, order-specific link. Opening never authorizes an upload."""
        try:
            if self.id!=source:
                raise ValueError('批次已切换，请刷新。')
            old, = [i for i in self.manager.store.get(source)['items'] if i['key']==key]
            new, = [i for i in self.manager.store.get(target)['items'] if i['key']==key]
            before, after = old.get('head') or old.get('basis') or {}, new.get('head') or new.get('basis') or {}
            if (old.get('rebuild_to')!=target or not before.get('oid') or
                    any(before.get(k)!=after.get(k) for k in ('oid','warehouse','number','store'))):
                raise ValueError('后继仓单依据已变化，请从原仓单核对。')
            self.manager.open_queue(target)
        except Exception as exc:
            self.note.setText('未切换批次。'+str(exc))

    def _observations(self, job, jobs):
        # A receipt update need not change the original upload sequence.
        # Reload once per ledger change, not once per row on every timer tick.
        from aoxiang_receipt_scope import saved_observations
        path=Path(self.manager.store.folder)/'component-state/state.sqlite'
        def stamp(p):
            try:
                stat=p.stat()
                return stat.st_mtime_ns,stat.st_size
            except FileNotFoundError:
                return None
        token=(job['id'],job['sequence'],stamp(path),stamp(path.with_name(path.name+'-wal')),
               tuple((j['id'],j['sequence']) for j in jobs if j['kind']=='receipt'))
        def pid(i):
            return i.get('purchase_id') or (i.get('package') or {}).get('id') or (i.get('result') or {}).get('purchase_id')
        if token!=getattr(self,'observation_token',None):
            self.observations=saved_observations(self.manager.store.folder,[pid(i) for i in job['items'] if pid(i)])
            self.observation_token=token
        for item in job['items']:
            if pid(item) in self.observations:
                item['platform_observation']=self.observations[pid(item)]
        return token

    def open_receipts(self):
        if not self.current:
            QMessageBox.information(self,'先选择批次','请先选择采购批次；全局有效采购单可从订单跟踪进入。');return
        rows = self.checked_rows() or [n for n in range(len(self.current['items'])) if not self.table.isRowHidden(n)]
        items = [self.current['items'][n] for n in rows]
        heads = [h for i in items if (h := i.get('head') or i.get('basis'))]
        if not heads:
            QMessageBox.information(self,'本批收货同步','本批当前范围没有可核对的仓单。')
            return
        open_receipt_selection(self,self.manager.host,heads)

    def selected(self):
        self.cancel_rebuild_wait()
        self.id = self.jobs.currentData();self.current = None;self.refresh()

    def refresh(self):
        try:
            jobs = self.manager.store.list()
            if self.id and all(j['id']!=self.id for j in jobs):
                try:
                    jobs.insert(0, self.manager.store.get(self.id))
                except ValueError:
                    # Never substitute the latest batch for a missing identity.
                    self.current = None
            selected = self.id or (jobs[-1]['id'] if jobs else None)
            with QSignalBlocker(self.jobs):
                self.jobs.clear()
                for j in jobs:
                    state_text='已受理，等待核对' if j['state']=='COMPLETED_WITH_ERRORS' and counts(j)['waiting'] and not counts(j)['review'] else STATES[j['state']]
                    if j['state'] == 'QUEUED' and any(automatic_purchase_wait(j, i) for i in j['items']):
                        state_text = '等待自动续跑'
                    self.jobs.addItem(datetime.fromtimestamp(j['created_at']).strftime('%m-%d %H:%M:%S') + ' · ' + KINDS[j['kind']] + ' · ' + state_text, j['id'])
                self.jobs.setCurrentIndex(self.jobs.findData(selected))
            self.id = selected
            job = next((j for j in jobs if j['id'] == selected), None)
            old_authorized = self.authorized_keys
            self.authorized_keys = self.manager.store.authorized_keys(selected) if job and job['kind'] == 'prepare' else set()
            active = bool(self.manager.worker and self.manager.worker.job['id'] == selected)
            note_text = business_note(self.manager.message if active or not job else job.get('message') or '')
            self.stop_btn.setEnabled(active)
            self.stop_btn.setVisible(active)
            self.retry_btn.setText('继续核对未完成采购' if job and job['kind']=='upload' else '重跑全部失败项')
            self.retry_btn.setEnabled(bool(job and job['state']!='CANCELLED' and (not active or job['kind']=='upload') and any(
                i['state'] in (('FAILED','REVIEW','ACCEPTED') if job['kind']=='upload' else ('FAILED',))
                and not automatic_purchase_wait(job, i) for i in job['items'])))
            self.new_batch_btn.setEnabled(bool(job and job['state']!='RUNNING' and not any(i['state'] in ('RUNNING','REVIEW') for i in job['items']) and any(i['state'] in ('PENDING','FAILED') for i in job['items'])))
            self.resume_btn.setEnabled(bool(job and job['state'] in ('PAUSED', 'FAILED')) and not active)
            self.resume_btn.setText('继续上次勾选范围' if job and 'dispatch_keys' in job else '继续整批未完任务')
            self.recover_btn.setEnabled(bool(job and recoverable(job) and not active))
            self.recover_btn.setVisible(self.recover_btn.isEnabled())
            self.recover_btn.setToolTip('继续执行原任务，可能继续原先授权的上传。已完成项保留。模板已变化请用「更新所选采购预览」。')
            self.selected_btn.setEnabled(bool(job and job['state'] not in ('RUNNING','CANCELLED') and not active and any(i['state'] in ('PENDING','FAILED','REVIEW') for i in job['items'])))
            self.delete_local_btn.setEnabled(bool(job and not active and any(local_preparation(i,job['kind']) for i in job['items'])))
            self.cancel_btn.setEnabled(bool(job and job['state'] in ('QUEUED', 'PAUSED', 'YIELDED', 'FAILED')) and not active)
            preview = bool(job and job['kind']=='prepare')
            fully_authorized = preview and bool(job['items']) and all(i['key'] in self.authorized_keys for i in job['items'])
            self.upload_btn.setVisible(preview and not fully_authorized)
            self.upload_policy.setVisible(preview and not fully_authorized)
            self.jobs.setEnabled(not self.authorizing)
            self.upload_available = bool(job and job['kind'] == 'prepare' and not active and
                (job['state'] in ('READY', 'COMPLETED_WITH_ERRORS', 'CANCELLED') or
                 job['state']=='PAUSED' and 'dispatch_keys' in job and not any(
                     i['key'] in job['dispatch_keys'] and i['state'] not in DONE_ITEM for i in job['items'])))
            self.end_local_btn.setEnabled(bool(job and not active and any(can_end_local(job,i) for i in job['items'])))
            self.update_rebuild_button(job)
            if not job:
                self.current = None
                self.detail_controls()
                self.summary.setText('原批次不存在或已移除。请回到原仓单核对，未切换到其他批次。' if selected
                                     else '尚无批次。付款核对页可勾选订单后批量生成采购预览。')
                self.note.clear()
                self.bar.reset()
                self.bar.setFormat('未选择批次')
                self.table.setRowCount(0)
                self.show_evidence()
                self.check_controls()
                return
            stamp=self._observations(job,jobs)
            if getattr(self,'blocked_at',None)==stamp:
                note_text = self.blocked_reason
            else:
                self.blocked_at=None
                self.note.setToolTip('')
            if self.pending_rebuild:
                note_text = self.WAITING_NOTE
            done = sum(i['state'] in DONE_ITEM for i in job['items'])
            self.bar.setRange(0, len(job['items']))
            from work_feedback import ax_facts
            facts=ax_facts(job)
            if job['kind']=='upload':
                phases = upload_totals(job)[0]
                self.bar.setValue(phases['已关联采购'])
                self.bar.setFormat(f'已关联采购 {phases["已关联采购"]} / {len(job["items"])} 单 · 需人工 {phases["需要人工处理"]} 单')
            else:
                self.bar.setValue(facts['done'])
                self.bar.setFormat(f'{facts["label"]} {facts["done"]} / {facts["total"]} 张 · 已检查 {done} 张 · 待处理 {facts["manual"]} 张')
            strip=getattr(getattr(self.manager,'host',None),'work_strip',None)
            meter=strip.entries.get(job['id']) if strip else None
            if not self.pending_rebuild and getattr(self,'blocked_at',None)!=stamp:
                if (active or job['state'] in ('QUEUED','YIELDED')):
                    clock=meter.pulse.timing(time.monotonic(),alive=bool(active and self.manager.worker.isRunning())) if meter else '等待开始'
                    note_text = clock+' · 可切页或收起，保持补货助手运行。'+note_text
                elif facts['manual'] and job.get('daily_preview') and job['kind']=='prepare':
                    note_text = '实付已保存，采购预览待恢复。请核对未完成项，无需重新确认付款。'
                elif job['state'] not in ('CANCELLED','PAUSED') and job['kind']=='receipt':
                    note_text = facts['next']
            self.note.setText(note_text)
            if preview and self.authorized_keys:
                ready=sum(bool(self.is_upload_ready(i)) for i in job['items'])
                claimed=sum(i['key'] in self.authorized_keys for i in job['items'])
                self.summary.setText(f'预览共 {len(job["items"])} 张 · 已转上传批次 {claimed} 张 · 尚可确认 {ready} 张 · 其余 {len(job["items"])-claimed-ready} 张请查看本项状态')
            else:
                summary_text = task_summary(job)
                if job['kind'] == 'upload':
                    if any(void_review(i) for i in job['items']):
                        summary_text += '。有作废单的收货依据待核，暂不能重建。'
                    if any(i['state']=='PENDING' and original_pending(i) for i in job['items']):
                        summary_text += '。有上传结果待核，请按原任务继续，勿重新建单。'
                    stale = sum(template_refresh_needed(i) for i in job['items'] if not automatic_purchase_wait(job, i))
                    if stale:
                        summary_text += f'。其中 {stale} 张模板已变化，本次未上传。请勾选后点「更新所选采购预览」。'
                    if any(i['state']=='BOUND' and not voided(i) for i in job['items']):
                        summary_text += '。这里显示本批上传回执，当前关联和收货资格以仓单核对结果为准。'
                self.summary.setText(summary_text)
            if (self.current and self.current['id'] == job['id'] and self.current['sequence'] == job['sequence']
                    and old_authorized == self.authorized_keys and getattr(self,'rendered_stamp',None)==stamp):
                self.update_authorization()
                return
            checked = {self.current['items'][i]['key'] for i in range(self.table.rowCount()) if self.current and i<len(self.current['items']) and getattr(self,'rendered_id',None)==job['id'] and self.table.item(i, 0) and self.table.item(i, 0).checkState() == Qt.CheckState.Checked}
            if self.inherited_preview == job['id'] and job['kind'] == 'prepare':
                checked.update(i['key'] for i in job['items'] if self.is_upload_ready(i))
            cursor = self.table.currentRow()
            previous = self.current['items'] if self.current and self.current['id']==job['id'] else ()
            current_key = previous[cursor]['item_id'] if 0 <= cursor < len(previous) else None
            position = self.table.verticalScrollBar().value()
            horizontal = self.table.horizontalScrollBar().value()
            self.rendered_id=job['id']
            self.current = job
            self.show_evidence()
            blocker = QSignalBlocker(self.table)
            self.table.setRowCount(len(job['items']))
            for n, i in enumerate(job['items']):
                self.table.setRowHeight(n,max(34, self.table.fontMetrics().height()+12))
                h = i.get('head') or i.get('basis') or {}
                selectable = (i['state'] in ('PREPARED','PENDING','FAILED','REVIEW','BOUND','ACCEPTED','VOIDED')
                              or i.get('rebuild_to') or local_preparation(i,job['kind']))
                if i['key'] in self.authorized_keys:
                    selectable = False
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable if selectable else Qt.ItemFlag.ItemIsEnabled)
                check.setCheckState(Qt.CheckState.Checked if selectable and i['key'] in checked else Qt.CheckState.Unchecked)
                self.table.setItem(n, 0, check)
                summary = i.get('summary') or {}
                auto_retry = automatic_purchase_wait(job, i)
                refresh_template = job['kind']=='upload' and template_refresh_needed(i)
                state_text='本地准备未通过，未生成采购预览' if local_preparation(i,job['kind']) and i['state'] in ('FAILED','REVIEW') else '本地准备已结束' if i.get('ended_locally') else STATES.get(i['state'], i['state'])
                if i.get('rebuild_to'):state_text='已结束并转入新预览'
                elif job['kind']=='upload' and i['state']!='BOUND' and (failure:=import_failure(i.get('purchase_observation'))):
                    state_text='导入失败' if failure['kind']=='failed' else '部分成功'
                elif waiting(i,job['kind']):state_text='已受理，等待核对'
                elif refresh_template:state_text='模板已变化，未上传'
                elif job['kind']=='upload' and i['state'] in ('FAILED','REVIEW'):state_text='采购结果需核对'
                elif void_review(i):state_text='已作废，收货待核'
                elif voided(i):state_text='平台已作废；常规同步已停止'
                elif job['kind']=='upload' and i['state']=='PENDING' and original_pending(i):state_text='上传结果待核'
                elif i.get('source_deleted'):state_text='原订单已删，平台记录保留'
                elif not i.get('ended_locally') and local_preparation(i,job['kind']) and (i.get('error') or {}).get('code')=='PURCHASE_ALREADY_RESERVED':state_text='重复本地预览，可结束'
                if auto_retry:
                    retry = i.get('verification_retry') or i['purchase_retry']
                    state_text = '等待自动核对' if retry['mode'] == 'verify' else '等待本地资料'
                is_queued=i['item_id'] in job.get('verification_queue', [])
                if is_queued and not auto_retry:state_text='已排入原单核对'
                if job['kind']=='upload' and not (refresh_template or i.get('rebuild_to') or voided(i)
                                                   or import_failure(i.get('purchase_observation'))):
                    state_text=upload_phase(job,i)
                note = business_note(item_message(i,job['kind'],auto_retry=auto_retry))
                if job['kind']=='receipt':
                    from receipt_continuity import PLATFORM,describe
                    if i.get('error'):note=describe(i['error'])
                    if i['state']=='PENDING' and (pending:=i.get('receipt_retry')):
                        state_text='等待平台原任务' if pending['code'] in PLATFORM else '自动恢复中'
                        note=f"下次检查 {datetime.fromtimestamp(pending['at']):%H:%M:%S} · "+note
                    elif i['state']=='OBSERVED':
                        note='已按原采购核对，等待后续收货'
                if auto_retry:
                    note = f"第 {retry['attempt']} 次重查 · {datetime.fromtimestamp(retry['at']):%H:%M:%S} 起 · "+note
                elif is_queued and job['kind']=='upload':
                    note = '已排入原单核对，仅查原任务。'+note
                if i['key'] in self.authorized_keys:state_text='已转原上传批次'
                values = [i.get('display_name') or h.get('name') or h.get('store'), h.get('warehouse'), h.get('number'), state_text,
                          summary.get('quantity', '—'), self.purchase_number(i) or '—',
                          note, '', summary.get('amount', '—'), summary.get('rounding_delta', '—'),
                          summary.get('sku_count', '—'), summary.get('payment_amount', '—')]
                for c, x in enumerate(values, 1):
                    item = QTableWidgetItem(str(x));item.setToolTip(str(x));self.table.setItem(n, c, item)
                if i.get('rebuild_to'):
                    self.table.setCellWidget(n,8,button('查看后继预览',lambda checked=False,source=job['id'],key=i['key'],target=i['rebuild_to']:self.view_rebuild(source,key,target)))
                elif i['key'] in self.authorized_keys:
                    b=button('查看原上传批次',lambda checked=False,source=job['id'],key=i['key']:self.view_upload(source,key))
                    self.table.setCellWidget(n,8,b)
                elif job['kind']=='upload' and i['state']=='PENDING' and original_pending(i) and not active:
                    self.table.setCellWidget(n,8,button('继续核对原任务',lambda checked=False,key=i['key']:self.recover_original([key])))
                elif refresh_template and not is_queued and not auto_retry:
                    b=button('更新本单预览',lambda checked=False,key=i['item_id']:self.rebuild_one(key))
                    b.setToolTip('仅核对这一张仓单。更新后仍须另行确认上传。')
                    b.setEnabled(job['state']!='RUNNING')
                    self.table.setCellWidget(n,8,b)
                elif job['kind']=='upload' and i['state'] in ('FAILED','REVIEW','ACCEPTED','BOUND') and not i.get('rebuild_to') and not i.get('source_deleted'):
                    action = '刷新原单状态' if i['state']=='BOUND' else '继续核对采购结果'
                    target = (job['id'], i['item_id'])
                    b = self.table.cellWidget(n,8)
                    if getattr(b,'purchase_target',None) != target:
                        b = button(action,lambda checked=False,ref=target:self.verify_row(*ref))
                        b.purchase_target = target
                        self.table.setCellWidget(n,8,b)
                    b.setText('已排入原单核对' if is_queued else action)
                    b.setAccessibleName(b.text())
                    b.setToolTip('采购单已关联。仅在平台状态变动时刷新原号，无需重传。' if i['state']=='BOUND' else action)
                    b.setEnabled(job['state']!='CANCELLED' and not is_queued and not auto_retry)
                elif i['state']=='ACCEPTED' and not active:
                    self.table.setCellWidget(n,8,button('继续核对原受理结果',lambda checked=False,key=i['key']:self.recover_original([key])))
                elif i['state'] in ('FAILED','REVIEW'):
                    b=button('继续核对采购结果' if job['kind']=='upload' else '核对原任务并继续' if i['state']=='REVIEW' else '重跑此任务',lambda checked=False,pos=n:self.retry([pos]))
                    b.setEnabled(job['state']!='CANCELLED');self.table.setCellWidget(n,8,b)
                else:self.table.removeCellWidget(n,8)
            if job['items']:
                row = next((n for n,i in enumerate(job['items']) if i['item_id'] == current_key), 0)
                if not previous or (current_key and row != cursor):
                    self.table.setCurrentCell(row, 1)
            self.joined.restrict(list(range(self.table.rowCount())))
            if previous:
                self.table.horizontalScrollBar().setValue(horizontal)
                self.table.verticalScrollBar().setValue(position)
            blocker.unblock()
            self.detail_controls()
            self.check_controls()
            self.rendered_stamp=stamp
        except Exception as exc:
            self.note.setText('读取队列失败：' + str(exc))

    def detail_controls(self):
        n=self.table.currentRow()
        item=self.current['items'][n] if self.current and 0<=n<len(self.current['items']) else None
        hint=''
        if item and self.current['kind']=='upload' and (voided(item) or item.get('rebuild_to') or
                item.get('error') or item['state'] in ('ACCEPTED','REVIEW') or original_pending(item)):
            msg=self.table.item(n,7)
            if msg and msg.text():
                hint=f"当前行 · {item['key']}　{msg.text()}"
        self.row_hint.setText(hint)
        self.row_hint.setVisible(bool(self.current and self.current['kind']=='upload'))
        self.preview_btn.setEnabled(bool(item and item.get('package')))
        self.reason_btn.setEnabled(bool(item and item.get('error')))
        self.reason_btn.setVisible(self.reason_btn.isEnabled())
        self.manual_btn.setEnabled(bool(item and item.get('package') and item.get('head')))

    def manual_purchase(self):
        n=self.table.currentRow()
        if not self.current or not 0<=n<len(self.current['items']):
            return
        item=self.current['items'][n]
        if item.get('head') and item.get('package'):
            from aoxiang_purchase_ui import open_purchase
            open_purchase(self,self.manager.host,item['head'],original_id=item['package']['id'])

    def failure_reason(self):
        n=self.table.currentRow()
        if not self.current or not 0<=n<len(self.current['items']):return
        item=self.current['items'][n];message=item_message(item,self.current['kind']) or '本项没有异常记录。'
        if self.current['kind']=='upload':
            head=item.get('head') or {};box=QMessageBox(self);box.setWindowTitle('采购状态与处理方法')
            box.setText((head.get('name') or head.get('store') or '')+' · '+head.get('warehouse','')+'\n'+item['key'])
            box.setInformativeText(message)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setStyleSheet('QLabel { min-width: 440px; }')
            box.setDetailedText(json.dumps({'原始记录':item.get('error'),'原任务状态':item.get('purchase_observation'),
                                          '本地采购任务':(item.get('package') or {}).get('id')},ensure_ascii=False,indent=2))
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
            ok=box.button(QMessageBox.StandardButton.Ok);ok.setText('知道了')
            for detail in box.findChildren(QPushButton):
                if detail is ok:continue
                detail.setText('查看技术详情');detail.setProperty('expanded',False)
                def toggle(_,b=detail):
                    expanded=not b.property('expanded');b.setProperty('expanded',expanded)
                    b.setText('收起技术详情' if expanded else '查看技术详情')
                detail.clicked.connect(toggle)
            box.exec();return
        if local_preparation(item,self.current['kind']):message+='\n本次未建立新的平台采购任务，未进入上传。可结束本地准备；不必为删除订单而确认付款。'
        else:message+='\n请核对原平台任务；本地停止不代表平台订单已撤销。'
        title='本地付款检查未通过' if local_preparation(item,self.current['kind']) and (item.get('error') or {}).get('code') in PAYMENT_PREPARATION_CODES else '任务原因'
        QMessageBox.information(self,title,message)

    def _selection_token(self):
        if not self.current or self.current['id'] != self.id or self.closed_review:
            return None
        return self.id, self.current['sequence'], tuple(self.current['items'][r]['key'] for r in self.checked_rows())

    def _check_selection(self, token, single=None):
        if not token or self._selection_token() != token or (single and not any(
                i['item_id']==single and not self.table.isRowHidden(n)
                for n,i in enumerate(self.current['items']))):
            raise ValueError('批次、版本或勾选范围已变化，本次未执行。请核对当前仓单。')

    def _confirm_selection(self, title, items, note, action):
        token = self._selection_token()
        if not token or not confirm_items(self, title, items, note, action):
            return None
        self._check_selection(token)
        self.manager.ensure_owner()
        return token

    def end_local(self):
        if not self.current:return
        items=[self.current['items'][n] for n in self.checked_rows()]
        if not items or not all(can_end_local(self.current,i) for i in items):
            QMessageBox.information(self,'选择本地准备','请只勾选未运行、未生成采购身份的本地准备项。');return
        try:
            scope = self._confirm_selection('结束所选本地准备', items, '只结束所列本地准备，未选任务和业务订单保留，不操作平台。', '结束本地准备')
            if not scope:return
            batch_id, sequence, keys = scope
            self.manager.store.end_local_items(batch_id,list(keys),sequence)
            self.manager.retire_upload(batch_id)
            self.current=None
            self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未结束',str(exc))

    def details(self):
        n = self.table.currentRow()
        if not self.current or n < 0:
            QMessageBox.information(self, '先选择订单', '请先点击要核对的订单行。');return
        p = self.current['items'][n].get('package')
        if not p:
            self.failure_reason();return
        try:
            from business_ui import run, grid
            from aoxiang_receipts import checked_json
            def read(progress, cancel):
                return checked_json(p['plan_file'], p['plan_sha256'])
            plan = run(self, read, (), '读取已冻结付款采购明细')
            d = QDialog(self);d.setWindowTitle('采购预览 · ' + plan['head']['number']);d.resize(950, 650)
            v = QVBoxLayout(d)
            from aoxiang_purchase_pricing import HEADERS, preview_rows
            v.addWidget(label(plan['head']['name'] + ' · ' + plan['head']['warehouse'] + ' · 付款数量 ' + plan['total_quantity'] + ' · 采购金额 ' + plan['total_amount'] + ' 元', 'section'))
            search = QLineEdit();search.setPlaceholderText('查找商品编码或名称');v.addWidget(search)
            table, model = grid(d, HEADERS, preview_rows(plan['rows']))
            from joined_filter_ui import business_grid
            business_grid('orders.ax.preview',d,v,table,'仅查明细 · 上传范围按已核对的完整采购预览')
            search.textChanged.connect(model.filter);v.addWidget(table, 1)
            v.addWidget(label('单价按原付款金额÷基础数量四舍五入到两位；采购金额按两位单价计算并四舍五入到分。逐项展示差额，原付款不变。', 'muted'))
            v.addWidget(button('关闭预览', d.accept));d.exec();d.deleteLater()
        except Exception as exc:QMessageBox.warning(self, '未打开采购明细', str(exc))

    def upload(self):
        if not self.current or not self.upload_available or self.authorizing:
            return
        prepared_id, expected_sequence = self.current['id'], self.current['sequence']
        positions = self.checked_uploads()
        if not positions:
            return
        options = {'follow_receipts':True} if self.current.get('daily_preview') and self.follow_receipts.isChecked() else {}
        return_on_success = self.guided_id == prepared_id and len(positions) == len(self.current['items'])
        registered = []

        def queued(job):
            registered.append(job['id'])
            self.manager.registered_upload(job)
            self.manager.tick()
            if self.id == prepared_id:
                self.id = job['id']
                self.current = None
                self.refresh()

        def finished(_):
            self.authorizing = False
            self.jobs.setEnabled(True)
            self.check_controls()
            if not self.isVisible() or (registered and return_on_success and self.id == registered[0]):
                self.accept()

        try:
            self.manager.ensure_owner()
            args = (prepared_id, positions, expected_sequence)
            if center := getattr(self.manager.host, 'production_tasks', None):
                def authorize(batch_id, selected, sequence, progress, cancel):
                    from runtime_support import checkpoint
                    checkpoint(cancel)
                    return self.manager.store.upload(batch_id, selected, sequence, **options)

                self.authorizing = True
                self.jobs.setEnabled(False)
                self.update_authorization()
                item = center.submit(authorize, args, '核对采购授权并登记上传', scope=f'{len(positions)} 张仓单',
                                     success=queued, failed=lambda text: self.note.setText('未开始上传 · '+text),
                                     finished=finished, route=lambda: self.manager.open_queue(prepared_id), cancellable=False)
                if item is None:
                    finished(None)
            else:
                queued(self.manager.store.upload(*args, **options))
        except Exception as exc:
            self.note.setText('未开始上传 · '+str(exc))

    def update_rebuild_button(self,job):
        self.rebuild_btn.setEnabled(bool(job and job['kind'] in ('prepare','upload') and job['state']!='RUNNING'
                                        and not self.manager.worker and not self.pending_rebuild and not self.reviewing))

    def cancel_rebuild_wait(self):
        if self.pending_rebuild:
            self.pending_rebuild=None
            self.update_rebuild_button(self.current)
            self.note.setText('已取消等待，未更新采购预览。')

    def rebuild_selected(self):
        if not self.current or self.pending_rebuild or self.reviewing:return
        selected = [self.current['items'][n] for n in self.checked_rows()]
        if not selected:
            QMessageBox.information(self, '选择更新范围', '请先勾选需要更新预览的仓单。')
            return
        self._review_rebuild(selected)

    def rebuild_one(self, item_id):
        if not self.current or self.pending_rebuild or self.reviewing:return
        for n, item in enumerate(self.current['items']):
            if item['item_id']==item_id and not self.table.isRowHidden(n) and template_refresh_needed(item):
                self._review_rebuild([item], single=item_id)
                return

    def _rebuild_message(self, text):
        self.blocked_at = getattr(self, 'rendered_stamp', None)
        self.blocked_reason = text
        self.note.setText(text)
        self.note.setToolTip(text)

    def _review_rebuild(self, selected, single=None):
        from business_ui import run
        from aoxiang_rebuild_review import review_selection
        token = self._selection_token()
        if not token:return
        batch_id, sequence, _ = token
        approved = None
        self.reviewing = True
        self.update_rebuild_button(self.current)
        try:
            if self.current['kind'] != 'prepare':
                args = (self.manager.store, self.manager.host.work_repository.path,
                        batch_id, sequence, [i['key'] for i in selected])
                reviews = run(self, review_selection, args, '核对原采购和付款依据')
                self._check_selection(token, single)
                approved = [r for r in reviews if r.eligible]
                accepted = confirm_rebuild(self, reviews)
                self._check_selection(token, single)
                if not approved:
                    first = reviews[0]
                    hint = first.reason
                    if first.decision == '待核原采购' and '继续核对原采购' not in hint:
                        hint += ' 请继续核对原采购。'
                    self._rebuild_message(f'未更新，已保留 {len(reviews)} 张。{first.order or first.item["key"]} · '+hint)
                    return
                if not accepted:
                    self._rebuild_message('已取消更新，原采购任务及勾选范围保留。')
                    return
                selected = [r.item for r in approved]
        except Cancelled:
            self._rebuild_message('已取消核对，未更新采购预览。')
            return
        except Exception as exc:
            self._rebuild_message('未更新采购预览 · '+str(exc))
            return
        finally:
            self.reviewing = False
            self.update_rebuild_button(self.current)
        self.pending_rebuild = (token, single, selected, time.monotonic()+10, approved)
        self._continue_rebuild(self.pending_rebuild)

    def _continue_rebuild(self, request):
        # Wait only for a local queue scan. Never silently expand the reviewed subset.
        if self.pending_rebuild is not request:return
        token, single, selected, deadline, approved = request
        batch_id, sequence, _ = token
        try:
            from business_ui import run
            from aoxiang_rebuild import current_heads
            from aoxiang_rebuild_review import verified_heads
            self._check_selection(token, single)
            self.manager.ensure_owner(for_maintenance=True)
            if self.manager.queue_reader and not self.manager.worker and time.monotonic()<deadline:
                self.rebuild_btn.setEnabled(False)
                self.note.setText(self.WAITING_NOTE)
                QTimer.singleShot(50,self,lambda:self._continue_rebuild(request))
                return
            with self.manager.maintenance():
                path = self.manager.host.work_repository.path
                if approved is None:
                    heads = run(self,current_heads,(path,selected),'核对仍有效的原仓单')
                else:
                    args = (self.manager.store, path, batch_id, sequence, approved)
                    heads = run(self,verified_heads,args,'复核已确认的仓单和付款依据')
                if self.pending_rebuild is not request:return
                self._check_selection(token, single)
                keys = [item['key'] for item in selected]
                job = self.manager.store.rebuild_selected(batch_id,keys,sequence,heads)
                self.manager.retire_upload(batch_id)
            self.pending_rebuild = None
            self.id=job['id'];self.current=None;self.inherited_preview=job['id'];self.manager.retry_queue();self.refresh()
        except Cancelled:
            self.pending_rebuild = None
            self._rebuild_message('已取消核对，未更新采购预览。')
        except Exception as exc:
            self.pending_rebuild = None
            self._rebuild_message('采购预览待处理 · '+str(exc))
        finally:
            self.update_rebuild_button(self.current)

    def retry(self,positions):
        try:
            self.manager.ensure_owner();self.manager.store.retry_items(self.id,positions,self.current['sequence']);self.manager.tick();self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未排入重跑',str(exc))

    def verify_row(self, batch, item_id):
        if not self.current or self.id != batch or self.current['id'] != batch:
            return
        for row,item in enumerate(self.current['items']):
            if item['item_id'] == item_id:
                if not self.table.isRowHidden(row) and item_id not in self.current.get('verification_queue',()):
                    # Disabling a focused cell button moves Qt focus to the
                    # next row. Pin details to the clicked order before enqueue.
                    table=self.table
                    scrolls=(table.horizontalScrollBar(),table.verticalScrollBar())
                    offsets=[bar.value() for bar in scrolls]
                    if table.cellWidget(row,8) and table.cellWidget(row,8).hasFocus():
                        table.setFocus(Qt.FocusReason.OtherFocusReason)
                    table.setCurrentCell(row,1)
                    for bar,offset in zip(scrolls,offsets):
                        bar.setValue(offset)
                    self.verify([item_id])
                return

    def verify(self,item_ids):
        try:
            self.manager.ensure_owner()
            self.manager.store.queue_verification(self.id,item_ids)
        except Exception as exc:
            QMessageBox.warning(self,'未排入原单核对',str(exc));return
        self.manager.tick();self.refresh()

    def retry_all(self):
        if self.current and self.current['kind']=='upload':
            return self.verify([i['item_id'] for i in self.current['items']
                                if i['state'] in ('FAILED','REVIEW','ACCEPTED')
                                and not automatic_purchase_wait(self.current, i)
                                and not i.get('rebuild_to') and not i.get('source_deleted')])
        if self.current:self.retry([i['position'] for i in self.current['items'] if i['state'] in (
            ('FAILED','REVIEW') if self.current['kind']=='upload' else ('FAILED',))])

    def finish_new(self):
        if not self.current:return
        if QMessageBox.question(self,'结束并新建执行批次','保留成功项，将原失败及未开始项移入新批。采购仍使用原任务号，不重建采购单。继续？',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        try:
            self.manager.ensure_owner();job=self.manager.store.finish_and_new(self.id,self.current['sequence']);self.id=job['id'];self.current=None;self.manager.tick();self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未新建批次',str(exc))

    def resume(self):
        try:self.manager.ensure_owner();self.manager.store.resume(self.id);self.manager.tick();self.refresh()
        except Exception as exc:QMessageBox.warning(self, '未继续', str(exc))

    def recover_original(self,keys=None):
        if not self.current:return
        if not isinstance(keys,list):
            keys=[self.current['items'][n]['key'] for n in self.checked_rows()] or None
            if self.joined.plan and not keys:
                self.note.setText('请勾选当前筛选中的仓单再恢复。恢复本批未完任务请先清除筛选。')
                return
        try:
            self.manager.ensure_owner()
            job=self.manager.store.recover_original(self.id,self.current['sequence'],keys)
            self.id=job['id'];self.current=None;self.manager.tick();self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未恢复原任务',str(exc))

    def execute_selected(self):
        if not self.current:return
        items = [self.current['items'][n] for n in self.checked_rows()]
        if not items:QMessageBox.information(self,'先勾选订单','请勾选未处理、失败或待核项。只执行这些勾选项。');return
        try:
            note = '只执行所列原任务，未勾选项保留。'
            if self.current['kind']=='upload':
                note += '可能继续已授权的上传，已有受理回执的按原任务核对。'
            scope = self._confirm_selection('仅执行勾选项', items, note, '执行所选')
            if not scope:return
            batch_id, sequence, keys = scope
            self.manager.store.execute_selected(batch_id,list(keys),sequence);self.manager.tick();self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未开始所选任务',str(exc))

    def delete_local(self):
        if not self.current:return
        items = [self.current['items'][n] for n in self.checked_rows()]
        if not items:QMessageBox.information(self,'先勾选订单','请勾选要移除的本地任务项。');return
        try:
            scope = self._confirm_selection('删除勾选本地任务', items, '只删除本地任务记录，业务订单保留。含平台采购身份的任务不能删除。', '删除本地任务')
            if not scope:return
            batch_id, sequence, keys = scope
            result=self.manager.store.delete_local_items(batch_id,list(keys),sequence)
            self.manager.retire_upload(batch_id)
            self.current=None
            if result is None:self.id=None
            self.refresh()
        except Exception as exc:QMessageBox.warning(self,'未删除本地任务',str(exc))

    def cancel(self):
        if QMessageBox.question(self, '取消剩余任务', '只取消本批剩余排队动作；已创建的平台单据与预留采购意图保留。确认取消？', QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:return
        try:
            self.manager.ensure_owner()
            self.manager.store.cancel_queued(self.id)
            self.manager.retire_upload(self.id)
            self.refresh()
        except Exception as exc:QMessageBox.warning(self, '未取消', str(exc))

    def done(self, result):
        self.pending_rebuild=None
        self.closed_review=True
        if self.authorizing:
            self.hide()
        else:
            self.timer.stop()
            super().done(result)


class ReceiptSelection(ComponentDialog):
    def __init__(self, parent, host, heads=None, *, client_factory=ProcessClient):
        super().__init__(parent)
        self.host, self.heads = host, heads
        self.folder = Path(host.repository.folder) / 'aoxiang'
        self.init_client(host, client_factory, control_only=bool(getattr(host, 'production_tasks', None)))
        self.started = False;self.worker = None;self._closing = self._can_close = self._close_done = False
        self.records = [];self.created_job = None
        self.poll = QTimer(self)
        self.setWindowTitle('批量收货同步 · 选择已关联采购单');self.resize(1040, 700)
        v = QVBoxLayout(self);v.addWidget(label('立即同步与周期计划分开。打开本页只读取本地记录；周期仅在应用运行时执行。', 'section'))
        self.search = QLineEdit();self.search.setPlaceholderText('筛选门店、仓、补货单号或采购单号');self.search.textChanged.connect(self.filter);v.addWidget(self.search)
        self.history_view=QCheckBox('显示历史及失效关联（仅查看，不执行同步）');self.history_view.toggled.connect(self.load);v.addWidget(self.history_view)
        self.table = QTableWidget(0, 6);self.table.setHorizontalHeaderLabels(['选择', '门店 / 仓', '补货单号', '采购单号', '周期计划', '平台 / 最终同步']);self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        from joined_filter_ui import table_subset
        self.joined=table_subset('orders.ax.receipt_scope',self,v,self.table,self.filter,
                                 scope='仅同步可见勾选采购单 · 关联明细沿用原单')
        v.addWidget(self.table, 1)
        row = QHBoxLayout();row.addWidget(button('勾选当前筛选', self.select_visible));row.addWidget(button('清空勾选', self.clear));self.now_btn = button('立即同步勾选采购单', self.enqueue, True);row.addWidget(self.now_btn);v.addLayout(row)
        row = QHBoxLayout();row.addWidget(QLabel('周期（分钟）'));self.minutes = QSpinBox();self.minutes.setRange(5, 1440);self.minutes.setValue(30);row.addWidget(self.minutes)
        self.enable_btn = button('启用勾选周期同步', lambda:self.configure(True));self.disable_btn = button('停止勾选周期同步', lambda:self.configure(False));row.addWidget(self.enable_btn);row.addWidget(self.disable_btn);v.addLayout(row)
        v.addWidget(label('30分钟仅为可修改的初始填写值，尚未实测平台负载；不点击启用就不会自动执行。已完成订单不再常规查询，最终实收待办单独恢复。', 'muted'))
        self.bar = QProgressBar();v.addWidget(self.bar);self.status = label('读取本地采购记录中…');self.status.setWordWrap(True);v.addWidget(self.status)
        v.addWidget(button('关闭', self.close));self.update_buttons();QTimer.singleShot(0, self.load)

    def update_buttons(self):
        ready = not self.worker and not self._closing
        for b in (self.now_btn, self.enable_btn, self.disable_btn):b.setEnabled(ready and any(r.get('eligible') for r in self.records))
        self.bar.setRange(0, 0 if self.worker else 1)
        if not self.worker:self.bar.setValue(1)

    def load(self):
        history=self.history_view.isChecked()
        def operation(_):
            self.ensure_client();items=[];states={}
            for action in ('purchase.list', 'receipt.list'):
                offset=0
                while True:
                    page=self.client.request(action,offset=offset,limit=100)
                    if action=='purchase.list':items.extend(r for r in page['items'] if r['state']=='BOUND')
                    else:states.update({r['id']:r for r in page['items']})
                    offset+=len(page['items'])
                    if offset>=page['total'] or not page['items']:break
            if self.heads is not None:
                keys={tuple(h.get(k) for k in ('number','store','warehouse')) for h in self.heads}
                items=[r for r in items if tuple(r['basis'].get(k) for k in ('number','store','warehouse')) in keys]
            from aoxiang_receipt_scope import assess,latest
            eligibility=assess(self.host.work_repository.path,[{'key':r['id'],'basis':r['basis']} for r in items])
            if self.heads is not None:
                # Older component bases lack an oid. assess recovers it only from
                # the hashed host plan. Never substitute a new order of the same name.
                def belongs(r,h):
                    basis=r['basis']
                    verified=eligibility[r['id']].get('head') or {}
                    return (all(basis.get(k,verified.get(k))==h[k]
                                for k in ('number','store','warehouse','oid','revision') if k in h)
                            and (not h.get('digest') or
                                 h['digest']==(basis.get('signedDigest') or basis.get('digest') or verified.get('digest'))))
                items=[r for h in self.heads for r in items if belongs(r,h)]
            output=[]
            for r in items:
                value=latest(r,states.get(r['id']));local=eligibility[r['id']]
                reason=local['reason'] or ('平台已作废，常规同步已停止' if value['platform_status']=='已作废' else '平台已完成，正式实收在原订单核对' if value['receipt_terminal'] else '')
                if value['final_only'] and not local['reason']:reason='只恢复原最终实收，不启用周期查询'
                value.update(eligible=local['eligible'] and (not value['receipt_terminal'] or value['final_only']),ineligible_reason=reason)
                if history or value['eligible']:output.append(value)
            return output
        self.run(operation,self.loaded)

    def loaded(self, records):
        self.records=records;self.render()
        self.status.setText(f"共 {len(records)} 张关联采购单，可同步 {sum(r.get('eligible',False) for r in records)} 张；"+('当前批次范围；' if self.heads is not None else '全部有效采购范围；')+'未连接平台。')

    def render(self):
        schedules={r['id']:r for r in self.host.aoxiang_workflows.store.schedules()};self.table.setRowCount(len(self.records))
        for n,r in enumerate(self.records):
            check=QTableWidgetItem();check.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable);check.setCheckState(Qt.CheckState.Unchecked);self.table.setItem(n,0,check)
            if not r.get('eligible'):check.setFlags(Qt.ItemFlag.ItemIsEnabled);check.setToolTip(r.get('ineligible_reason','仅供审计查看'))
            s=schedules.get(r['id'],{});plan=('已完成停止' if s.get('terminal') else str(s['interval_seconds']//60)+'分钟' if s.get('enabled') else '未启用')
            if s.get('final_pending'):plan+=' · 最终同步待办'
            from aoxiang_receipt_ui import STATES as RECEIPT_STATES
            target=r.get('target') or (r.get('intent') or {}).get('target') or {}
            store=target.get('displayName') or r['basis']['store']
            values=[store+' / '+r['basis']['warehouse'],r['basis']['number'],r['binding']['orderId'],plan,r.get('ineligible_reason') or r.get('platform_status','')+' · '+RECEIPT_STATES.get(r['receipt_state'],r['receipt_state'])]
            for c,x in enumerate(values,1):self.table.setItem(n,c,QTableWidgetItem(x))
        for c,w in enumerate((50,190,270,180,150,160)):self.table.setColumnWidth(c,w)
        self.filter()

    def filter(self):
        tokens=self.search.text().lower().split()
        self.joined.restrict([n for n,r in enumerate(self.records) if all(t in str(r).lower() for t in tokens)])

    def select_visible(self):
        for n in range(len(self.records)):
            if not self.table.isRowHidden(n) and self.records[n].get('eligible'):self.table.item(n,0).setCheckState(Qt.CheckState.Checked)

    def clear(self):
        for n in range(len(self.records)):self.table.item(n,0).setCheckState(Qt.CheckState.Unchecked)

    def selected(self):
        return [r for n,r in enumerate(self.records) if not self.table.isRowHidden(n) and r.get('eligible') and self.table.item(n,0).checkState()==Qt.CheckState.Checked]

    def enqueue(self):
        try:
            self.host.aoxiang_workflows.ensure_owner()
            if center := getattr(self.host, 'production_tasks', None):
                enqueue_receipts(self.host, self.selected())
                self.close()
                return
            self.created_job=self.host.aoxiang_workflows.store.continue_receipts(self.selected());self.close()
        except Exception as exc:QMessageBox.warning(self,'未加入队列',str(exc))

    def configure(self,enabled):
        records=self.selected()
        if not records:QMessageBox.information(self,'先选择范围','请先勾选采购单。');return
        if enabled and any(r.get('final_only') for r in records):
            self.status.setText('已完成采购仅能点「立即同步勾选采购单」恢复最终实收，不能再开启周期同步。')
            return
        if enabled and QMessageBox.question(self,'启用周期同步',f'启用勾选的 {len(records)} 单，每 {self.minutes.value()} 分钟查询一次，仅在应用运行时执行。\n完整终态验收后自动保存正式实收；已有人工收货或依据变化时停止待核。',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        try:
            self.host.aoxiang_workflows.ensure_owner()
            self.host.aoxiang_workflows.store.configure_schedules(records,self.minutes.value(),enabled);self.render();self.status.setText('周期计划已保存；当前人工窗口关闭后后台才能接管连接。')
        except Exception as exc:QMessageBox.warning(self,'未保存周期计划',str(exc))


def open_receipt_selection(parent, host, heads=None):
    if center := getattr(host, 'production_tasks', None):
        scope = tuple((h['oid'], h['warehouse']) for h in heads or ())
        return center.show_view(('ax-receipt-selection', scope), lambda:ReceiptSelection(host,host,heads))
    dialog=ReceiptSelection(parent,host,heads)
    proceed=show_modal(host,dialog)
    if proceed and dialog.created_job:host.aoxiang_workflows.open_queue(dialog.created_job['id'])


def enqueue_receipts(host, records):
    from runtime_support import checkpoint
    if not records:
        raise ValueError('请勾选已关联采购单')
    manager = host.aoxiang_workflows
    manager.ensure_owner()
    ready = {}

    def enqueue(progress, cancel):
        checkpoint(cancel)
        return manager.store.continue_receipts(records)

    def registered(job):
        ready['id'] = job['id']
        manager.tick()
        if console := getattr(host, 'home_console', None):
            console.read_metadata()

    def show():
        if ready.get('id'):
            manager.open_queue(ready['id'])
        else:
            host.production_tasks.notice('登记实收同步','本次尚无已登记批次，请查看登记结果。')

    return host.production_tasks.submit(enqueue, (), '登记实收同步',
                                        scope=f'{len(records)} 张采购单', route=show, success=registered,
                                        key=('register-receipts', tuple(sorted(r['id'] for r in records))),
                                        outcome=lambda j:('COMPLETE',f"已交给原翱象队列，共 {len(j.get('matched_batches') or [j])} 批。已在核对的单据沿原任务继续，可以收起窗口。"))


def prepare_selected(parent, host, heads, *, saved=False, guided=False):
    if host.closing:
        return
    if not heads:
        QMessageBox.information(parent, '先选择范围', '请先勾选已确认付款的仓单。')
        return
    center = getattr(host, 'production_tasks', None)
    if center and saved and guided:
        return queue_preview_after_payment(host, heads)
    from platform_order_scope import choose
    from special_settlement import resolve_head
    try:
        heads=list({h['oid']+'|'+h['warehouse']:h for h in (resolve_head(host.work_repository.path,x) for x in heads)}.values())
    except ValueError as exc:
        QMessageBox.warning(parent,'核对开业采购组',str(exc))
        return
    heads=choose(parent,host.work_repository.path,heads)
    if not heads:return
    from aoxiang_preview_ui import PreviewScope
    if center:
        key = ('ax-preview-scope', tuple((h['oid'],h['warehouse'],h['revision']) for h in heads))
        def make_view():
            view = PreviewScope(host,host,heads,saved=saved)
            QTimer.singleShot(0, view, view.refresh)
            return view
        existing = center.views.get(key)
        view = center.show_view(key, make_view)
        if existing is not None and not view.busy:
            view.refresh()
        return view
    dialog = PreviewScope(parent, host, heads, saved=saved, guided=guided)
    try:
        dialog.refresh()
        if host.closing:
            return
        dialog.exec()
        job = dialog.created_job
    finally:
        dialog.deleteLater()
    if job and not host.closing:
        host.aoxiang_workflows.tick()
        host.aoxiang_workflows.open_queue(job['id'], guided=guided)
    return job


def submit_preview(host, heads, *, success=None, failed=None, finished=None):
    from aoxiang_preview_scope import enqueue
    manager = host.aoxiang_workflows
    manager.ensure_owner()
    original = {}
    def ready(value):
        original.update(value)
        manager.tick()
        if success:
            success(value)
    def show():
        if original.get('id'):
            manager.open_queue(original['id'])
        else:
            host.production_tasks.notice('登记翱象采购预览','本次尚无已登记批次，请查看登记结果。')
    return host.production_tasks.submit(enqueue, (manager.store, heads), '登记翱象采购预览',
                                        scope=f'{len(heads)} 张仓单', success=ready, failed=failed, finished=finished,
                                        route=show)


def queue_preview_after_payment(host, heads):
    from daily_purchase_continuity import reconcile as transfer, request_key
    manager, center = host.aoxiang_workflows, host.production_tasks
    path = host.work_repository.path
    original = {}
    request = request_key(heads)
    identity = ('paid-preview', request)

    def prepare(progress, cancel):
        from sqlite_write import CommitBusy
        for attempt,delay in enumerate((0,.3,1.5,5)):
            if delay:
                progress(f'实际付款已保存，采购预览准备未完成，无需重新确认付款。第 {attempt} 次核对原批次，{delay:g} 秒后继续')
                if cancel is not None and cancel.wait(delay):
                    raise Cancelled()
                if cancel is None:
                    time.sleep(delay)
            try:
                return transfer(path,manager.store,heads,progress,cancel)
            except (OSError, sqlite3.OperationalError, CommitBusy) as exc:
                if isinstance(exc,sqlite3.OperationalError) and not database_busy(exc):
                    raise
                if attempt==3:
                    raise ValueError('实际付款已保存，采购预览准备未完成，无需重新确认付款。请仅重试预览。') from exc

    def route():
        if jobs := original.get('jobs'):
            manager.open_queue(jobs[0]['id'], guided=True)
        elif batches := original.get('originals'):
            manager.open_queue(batches[0], guided=True)
        else:
            prepare_selected(host,host,heads,saved=True)

    def retry():
        if not host.closing:
            queue_preview_after_payment(host, heads)

    def ready(value):
        original.update(value)
        for ref in {(h['oid'], h['warehouse']) for h in heads}:
            for key in tuple(center.decisions):
                if key[:3] == ('payment-issue', *ref):
                    center.decisions.pop(key)
        if value['jobs']:
            manager.tick()
        blocked = [r for r in value['rows'] if (r['state'] == 'blocked' or r.get('requires_review'))
                   and r.get('code') != 'PAYMENT_ZERO_QUANTITY']
        if blocked:
            publish_payment_issues(host, blocked)
        if console := getattr(host, 'home_console', None):
            console.read_metadata()

    def outcome(value):
        if value['jobs']:
            count = value['ready']
            missing = len(value['rows']) - count
            return ('PARTIAL' if missing else 'COMPLETE',
                    f'{count} 张进入采购预览 · {missing} 张继续在原付款仓单核对')
        if value['originals']:
            return 'REVIEW', '实付已保存，已有原采购任务，请继续原批次'
        if all(r['state']=='linked' for r in value['rows']):
            return 'COMPLETE', '实付已保存，原采购已关联，无需重建'
        return 'REVIEW', '实付已保存，采购范围需核对，点击查看本批'

    try:
        manager.ensure_owner()
    except ValueError as exc:
        manager.check_handoffs = True
        center.notice('实际付款已保存，采购预览准备未完成，无需重新确认付款。', str(exc))
        if strip:=getattr(host,'work_strip',None):
            strip.paid_failure(identity,len(heads),str(exc),route,retry)
        return
    for old in center.items:
        if old.key == identity and not old.worker:
            old.recover = None
    return center.submit(prepare, (), '实付已保存 · 准备采购预览', scope=f'{len(heads)} 张仓单',
                         route=route, recover=retry, success=ready, outcome=outcome, key=identity, cancellable=False,
                         resources=(('paid-continuation',request),),
                         order_refs=[(h['oid'], h['warehouse']) for h in heads])


def replace_unsubmitted_preview(path, store, row, cancel):
    from aoxiang_payment_preflight import preflight_payment

    head = row['head']
    job = store.get(row['batch'])
    item = next((item for item in job['items'] if item['key'] == head['number']), None)
    if not item or job['kind'] != 'prepare' or item.get('expected_payment') == head['preview_payment']:
        return None
    try:
        facts = preflight_payment(path, head, expected=head['preview_payment'], require_quantity=True, cancel=cancel)
        return store.rebuild_selected(job['id'], [item['key']], job['sequence'],
                                      [{**head, 'preview_payment':facts['payment']}], unsubmitted=True)
    except ValueError as exc:
        row.update(requires_review=True, message=str(exc))
        return None


def publish_payment_issues(host, rows):
    from functools import partial
    from business_decisions import Decision

    center = host.production_tasks
    for row in rows:
        head = row['head']
        token = head.get('preview_payment') or {}
        ref = (head['oid'], head['warehouse'])
        identity = ('payment-issue', *ref, token.get('version'), token.get('digest'))
        for key in tuple(center.decisions):
            if key[:3] == identity[:3]:
                center.decisions.pop(key)

        def current(head=head):
            data = host.home_tasks.data
            return data is None or any(r['oid'] == head['oid'] and r['warehouse'] == head['warehouse']
                                       and r['revision'] == head['revision'] for r in data['unfinished'])

        center.publish_decision(Decision(identity, '付款资料需核对', head['number']+' · '+row['message'],
                                         '处理本仓付款', partial(host.fulfillment.open_handoff, 'payment', [head]),
                                         notice=True), current)


def install(host):
    host.aoxiang_workflows = Manager(host)
    host.aoxiang_workflows.purchase_links_changed.connect(host.followup.refresh_purchase_progress)
