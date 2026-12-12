"""Shared JST transport with exclusive maintenance and scoped collection leases."""
from contextlib import contextmanager
import threading
import time
import uuid
from pathlib import Path
from catalog_sync_client import Client, ComponentError
from runtime_support import checkpoint, ResourceWait


class SessionOwner:
    def __init__(self, folder, factory=Client, resources=None, *, on_idle=None):
        self.folder, self.factory = Path(folder).resolve(), factory
        self.client, self.capabilities = None, {}
        self.ready, self.resources = False, resources
        self.lock = threading.RLock()
        self.transport_lock = threading.RLock()
        self.leases = {}
        self.waiters = []
        self.scheduled_waiters = 0
        self.scheduled_queued = False
        self.on_idle = on_idle

    def _notify_idle(self):
        if self.on_idle and not (self.leases or self.waiters or self.scheduled_waiters or self.scheduled_queued):
            self.on_idle()

    @property
    def lease(self):
        with self.lock:
            return next(iter(self.leases.values()), None)

    def acquire(self, warehouses=None):
        scope = frozenset(warehouses or ())
        if scope - {'山东仓', '河北仓'}:
            raise ValueError('聚水潭操作仓无效')
        with self.lock:
            if scope and self.resources and hasattr(self.resources,'check') and self.resources.check()=='protected':
                raise ComponentError('RESOURCE_WAIT', '内存处于保护档，等待资源恢复后再连接本仓')
            limit = self.resources.warehouse_slots() if scope and self.resources else 1
            if limit < 2:
                scope = frozenset()
            if self.leases and (not scope or not self.capabilities.get('warehouse_slots') or any(
                    not item.scope or item.scope & scope for item in self.leases.values())):
                raise ComponentError('BUSY', '所需聚水潭浏览器在使用中，等待原操作安全结束')
            lease = SessionLease(self, scope)
            self.leases[lease.id] = lease
            return lease

    def acquire_background(self, warehouse=None):
        """A background reader can begin only in an otherwise idle session."""
        with self.lock:
            if self.scheduled_waiters or self.scheduled_queued or self.leases or self.waiters:
                return None
            scoped = (warehouse in ('山东仓', '河北仓') and self.capabilities.get('warehouse_slots')
                      and self.capabilities.get('background_payment_slot'))
            lease = self.acquire([warehouse] if scoped else None)
            lease.background_read = True
            return lease

    @contextmanager
    def scheduled_catalog_priority(self):
        # One continuous reservation across both refreshes. Never leave a gap
        # for the next low-priority order while switching warehouses.
        with self.lock:
            self.scheduled_waiters += 1
            occupied = frozenset(w for lease in self.leases.values()
                                 if lease.background_read for w in lease.scope)
        try:
            yield occupied
        finally:
            with self.lock:
                self.scheduled_waiters -= 1
                self._notify_idle()

    def acquire_scheduled(self, warehouses, cancel, progress):
        # Foreground work and resource pressure keep their normal defer policy.
        # Only the low-priority reader must hand over its slot after this order.
        with self.lock:
            try:
                return self.acquire(warehouses)
            except ComponentError as error:
                if error.code != 'BUSY' or not any(x.background_read for x in self.leases.values()):
                    raise
        return self.acquire_wait(warehouses or (), cancel, progress, scheduled=True)

    @property
    def scheduled_waiting(self):
        with self.lock:
            return self.scheduled_queued or self.scheduled_waiters > 0

    def set_scheduled_queue(self, queued):
        with self.lock:
            previously_queued = self.scheduled_queued
            self.scheduled_queued = bool(queued)
            if previously_queued and not self.scheduled_queued:
                self._notify_idle()

    def acquire_wait(self, warehouses, cancel, progress, *, scheduled=False):
        if scheduled:
            with self.lock:
                self.scheduled_waiters += 1
        try:
            return self._wait_for_warehouses(warehouses, cancel, progress)
        finally:
            if scheduled:
                with self.lock:
                    self.scheduled_waiters -= 1
                    self._notify_idle()

    def _wait_for_warehouses(self, warehouses, cancel, progress):
        request = object(), frozenset(warehouses)
        deadline = time.monotonic() + 900
        with self.lock:
            self.waiters.append(request)
        try:
            while True:
                checkpoint(cancel)
                try:
                    with self.lock:
                        scoped = bool(self.capabilities.get('warehouse_slots') and self.resources and
                                      self.resources.warehouse_slots() >= 2)
                        earlier = self.waiters[:self.waiters.index(request)]
                        if any(not scoped or not request[1] or not scope or scope & request[1]
                               for _,scope in earlier):
                            raise ComponentError('BUSY', '前方有同仓聚水潭操作在排队')
                        return self.acquire(warehouses)
                except ComponentError as error:
                    if error.code not in ('BUSY','RESOURCE_WAIT') or time.monotonic() >= deadline:
                        raise
                    message = str(error)
                progress(ResourceWait(message+(' · ' + '、'.join(warehouses) if warehouses else '')))
                cancel.wait(.3) if cancel else time.sleep(.3)
        finally:
            with self.lock:
                self.waiters.remove(request)
                self._notify_idle()

    def start(self):
        # Startup and reconnect can wait for the component. Readers of lease state
        # in the UI must not enter that transport lock.
        with self.transport_lock:
            if self.client is not None:
                if self.ready and self.client.running and not self.client.error:
                    return
                if self.client.running and not self.client.error:
                    raise ComponentError('CONNECTION_NEEDS_REVIEW', '原采集连接未就绪；请先安全结束原连接，不重复启动')
                if self.client.running and len(self.leases) > 1:
                    raise ComponentError('CONNECTION_NEEDS_REVIEW', '原聚水潭连接尚有活动仓项，等待原操作释放')
                if not self.close():
                    raise ComponentError('CLOSING', '原采集进程尚未安全退出')
            self.client = self.factory(self.folder)
            self.ready = False
            capabilities = self.client.start() or {}
            with self.lock:
                self.capabilities = capabilities
                self.ready = True
                self._notify_idle()

    def control(self, action, **values):
        if action not in ('sync.status', 'sync.acknowledge_adoption'):
            raise ValueError('控制连接仅用于查回批次及登记已采用凭据')
        with self.transport_lock:
            self.start()
            client = self.client
        return client.request(action, **values)

    def read_status(self, **values):
        return self.control('sync.status', **values)

    def close(self, timeout=.5):
        with self.transport_lock:
            if self.client is not None and not self.client.close(timeout=timeout):
                return False
            with self.lock:
                self.client, self.ready, self.capabilities = None, False, {}
            return True


class SessionLease:
    def __init__(self, owner, scope):
        self.background_read = False
        self.owner, self.scope, self.id = owner, scope, uuid.uuid4().hex
        self.started = self.released = self.closing = False

    @property
    def folder(self):
        return self.owner.folder

    @property
    def running(self):
        return not self.released and bool(self.owner.client and self.owner.client.running)

    def start(self):
        if self.released:
            raise ComponentError('SESSION_RELEASED', '当前窗口已释放聚水潭操作权')
        self.owner.start()
        self.started = True

    def request(self, action, **values):
        if self.released or not self.started:
            raise ComponentError('SESSION_RELEASED', '尚未取得聚水潭操作权')
        if self.scope and self.owner.capabilities.get('warehouse_slots'):
            values = {**values, 'scoped': True, 'lease_id': self.id, 'scope': sorted(self.scope)}
        return self.owner.client.request(action, **values)

    def reconnect(self, warehouse):
        """Explicit recovery; healthy components disconnect only the selected account."""
        if self.released:
            raise ComponentError('SESSION_RELEASED', '当前窗口已释放聚水潭操作权')
        client = self.owner.client
        if client is not None and (not client.running or client.error):
            if client.running and len(self.owner.leases) > 1 or not self.owner.close():
                raise ComponentError('CLOSING', '原采集连接正在安全退出，请等待后再重连')
            self.started = False
        self.start()
        return self.request('session.reset', warehouse=warehouse)

    def close(self, timeout=.5):
        if self.released:
            return True
        with self.owner.transport_lock:
            with self.owner.lock:
                if self.owner.leases.get(self.id) is not self:
                    raise ComponentError('SESSION_CONFLICT', '聚水潭操作权已变化')
                self.closing = True
            client = self.owner.client
            if client is not None and self.started:
                acknowledged = False
                if self.owner.ready and client.running and not client.error:
                    try:
                        if not self.request('session.release', timeout=max(5, timeout))['idle']:
                            return False
                        acknowledged = True
                    except Exception:
                        pass
                with self.owner.lock:
                    active = any(not item.closing for item in self.owner.leases.values())
                if not acknowledged and (client.running and active
                                         or not self.owner.close(timeout)):
                    # Another warehouse may still be using the original process.
                    return False
            elif client is not None and not self.owner.ready and not self.owner.close(timeout):
                return False
            with self.owner.lock:
                del self.owner.leases[self.id]
                self.released = True
                self.owner._notify_idle()
        return True
