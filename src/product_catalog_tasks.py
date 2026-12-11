"""One shared Qt reader and the existing per-warehouse refresh controls."""
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, Slot

from app_defaults import WAREHOUSES
from product_catalog import Cache
from runtime_support import Cancelled
from ui_controls import button
from work_repository import today


class Reply(QObject):
    finished = Signal(int, object, str)


class ReadTask(QRunnable):
    def __init__(self, reply, serial, operation, cancel):
        super().__init__()
        self.reply, self.serial, self.operation, self.cancel = reply, serial, operation, cancel

    def run(self):
        try:
            answer = self.operation(self.cancel)
        except Cancelled:
            return
        except Exception as exc:
            self.reply.finished.emit(self.serial, None, str(exc))
        else:
            self.reply.finished.emit(self.serial, answer, '')


class LatestRead(QObject):
    ready = Signal(object, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.reply = Reply()
        self.reply.finished.connect(self.finished)
        self.serial = 0
        self.cancel = Event()

    def submit(self, operation):
        self.stop()
        self.cancel = Event()
        QThreadPool.globalInstance().start(ReadTask(self.reply, self.serial, operation, self.cancel))

    def stop(self):
        self.serial += 1
        self.cancel.set()

    @Slot(int, object, str)
    def finished(self, serial, value, error):
        if serial == self.serial:
            self.ready.emit(value, error)


class CatalogManager(QObject):
    loaded = Signal(object)
    load_error = Signal(str)
    progress = Signal(str)
    refresh_progress = Signal(str, str, str)

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.cache = Cache(host.catalog_repository, host.work_repository.path)
        self.data = None
        self.error = ''
        self.work = LatestRead(self)
        self.work.ready.connect(self.accept)
        self.loading = False
        self.pending = False
        self.retry = False
        self.include_originals = False
        self.refresh_status = {}
        self.schedule_timer = QTimer(self)
        self.schedule_timer.setSingleShot(True)
        self.schedule_timer.setInterval(40)
        self.schedule_timer.timeout.connect(self.load)
        host.daily_desk.prepare.controls.catalog_refresh_changed.connect(self.relay)

    def schedule(self, *, retry=False):
        if self.host.closing:
            return
        self.retry = self.retry or retry
        if self.loading:
            self.pending = True
        else:
            self.schedule_timer.start()

    @Slot()
    def load(self):
        self.loading = True
        self.pending = False
        retry, self.retry = self.retry, False
        day = today()
        originals, self.include_originals = self.include_originals, False
        self.progress.emit('读取本地商品目录…')
        self.work.submit(lambda cancel: self.cache.load(day,self.progress.emit,cancel,retry=retry,
                                                       include_originals=originals))

    @Slot(object, str)
    def accept(self, data, error):
        self.loading = False
        self.error = error
        if self.host.closing:
            return
        if error:
            self.load_error.emit(error)
        else:
            self.data = data
            self.loaded.emit(data)
            self.include_originals = data.enrichment_pending
        if self.pending or self.include_originals:
            self.schedule()

    @Slot(str, str, str)
    def relay(self, warehouse, status, reason):
        self.refresh_status[warehouse] = status, reason
        self.refresh_progress.emit(warehouse, status, reason)

    def refresh(self, warehouses):
        if not self.host.daily_desk.prepare.controls.start_refresh(warehouses):
            self.load_error.emit('当前无法启动商品资料刷新。可继续查询最近成功发布的资料。')

    def actions(self):
        return (button('一键刷新双仓', lambda: self.refresh(WAREHOUSES), True),
                *(button('刷新'+wh, lambda checked=False, w=wh: self.refresh((w,))) for wh in WAREHOUSES))


def manager(host):
    current = getattr(host, 'public_products', None)
    if current is None:
        current = host.public_products = CatalogManager(host)
    return current
