"""Admission of optional store simulations. Never replay or delay a committed write."""
from collections import deque
from contextlib import contextmanager
from functools import wraps
from threading import RLock
from time import monotonic
import os

from work_memory import snapshot

MIB = 1024 ** 2
GIB = 1024 * MIB
SLOW = .35
FAST = .15
HIGH_BYTES = 179 * MIB


class Admission:
    """Hold each grant in full until that store's result is safe, across ALL samples."""
    def __init__(self, provider=snapshot, clock=monotonic):
        self.lock = RLock()
        self.provider, self.clock = provider, clock
        self.formal = set()
        self.grants = {}
        self.host_grants = {}
        self.history = deque(maxlen=256)
        self.writes = deque(maxlen=5)
        self.congested_until = 0
        self.clear_since = None
        self.tight = False
        self.writers = 0
        self.pending = {}
        self.shutdown = False

    def enter(self, key):
        with self.lock:
            self.formal.add(key)

    def leave(self, key):
        with self.lock:
            self.formal.discard(key)

    @contextmanager
    def priority(self):
        ticket = object()
        self.enter(ticket)
        try:
            yield
        finally:
            self.leave(ticket)

    def observe(self, queue, waiting, held):
        """Receive queue, lock acquisition and actual write-to-commit time separately."""
        now = self.clock()
        with self.lock:
            self.writes.append((now, queue, waiting, held))
            recent = [item for item in self.writes if now - item[0] <= 12]
            slow = sum(max(w, h) >= SLOW for _, _, w, h in recent)
            if queue >= 2 or max(waiting, held) >= 1.5 or (max(waiting, held) >= SLOW and slow >= 3):
                self.congested_until = now + 6
            elif len(recent) >= 3 and all(max(x[1:]) < FAST for x in recent[-3:]):
                self.congested_until = 0

    @contextmanager
    def writing(self):
        with self.lock:
            self.writers += 1
        try:
            yield
        finally:
            with self.lock:
                self.writers -= 1

    @contextmanager
    def payload(self, size):
        """A prepared workbench payload waiting to be durably committed, not a forecast."""
        ticket = object()
        with self.lock:
            self.pending[ticket] = (max(0, size), self.clock())
        try:
            from host_admission import pending
            with pending(size):
                yield
        finally:
            with self.lock:
                self.pending.pop(ticket, None)

    def pressure(self):
        with self.lock:
            now = self.clock()
            if sum(item[0] for item in self.pending.values()) >= HIGH_BYTES:
                return '待写资料较多，等待提交'
            if any(now-t >= 2 for _, t in self.pending.values()):
                return '前序写入等待较久，待提交后接续'
            if self.writers or self.congested_until > now:
                return '优先完成资料写入，待提交压力回落'
            return ''

    def reserved(self):
        with self.lock:
            return sum(self.grants.values())

    def acquire(self, ticket, required):
        """Return a wait reason, or reserve a single dispatch. Only sample whole-machine counters."""
        with self.lock:
            if ticket in self.grants:
                raise ValueError('本店已在测算')
            now = self.clock()
            if self.shutdown:
                return '程序正在退出，保留已完成门店'
            if self.formal:
                return '正式作业优先，待释放后自动接续'
            if sum(item[0] for item in self.pending.values()) >= HIGH_BYTES:
                return '待写资料较多，等待提交'
            if any(now-t >= 2 for _, t in self.pending.values()):
                return '前序写入等待较久，待提交后接续'
            if self.writers or self.congested_until > now:
                return '优先完成资料写入，待提交压力回落'
            try:
                counters = self.provider()
            except (ValueError, OSError, RuntimeError):
                counters = {}
            physical = counters.get('physical_available_bytes')
            limit, used = counters.get('commit_limit_bytes'), counters.get('commit_total_bytes')
            commit = limit - used if limit is not None and used is not None else None
            unknown = physical is None or commit is None
            reserved = self.reserved()
            # Unpaired readings do not release a reservation. A sampled increase
            # can only make this deliberately conservative estimate smaller.
            room = [(physical - 1536*MIB, '物理内存')] if physical is not None else []
            if commit is not None:
                room.append((commit - GIB, '提交余量'))
            reason = ''
            if len(self.grants) >= (1 if unknown else lanes()):
                reason = '等待在算门店完成'
            elif room and min(room)[0] < required + reserved:
                self.tight = True
                self.clear_since = None
                reason = min(room)[1] + '不足，等待资源恢复'
            elif self.tight:
                if self.clear_since is None:
                    self.clear_since = now
                if now - self.clear_since < .6:
                    reason = '资源恢复观察中'
                else:
                    self.tight = False
            if not reason and self is shared:
                from host_admission import Lease
                lease = Lease('optional')
                reason = lease.reserve(required,self.provider,limit=lanes())
                if not reason:
                    self.host_grants[ticket] = lease
            if not reason:
                self.grants[ticket] = required
            self.history.append(dict(at=now, physical=physical, commit=commit, before=reserved,
                                     request=required, reason=reason, active=len(self.grants)))
            return reason

    def release(self, ticket):
        with self.lock:
            self.grants.pop(ticket, None)
            lease = self.host_grants.pop(ticket,None)
            if lease:
                lease.close()


def lanes():
    return max(1, min(8, (os.cpu_count() or 2)//3))


shared = Admission()


def formal(func):
    @wraps(func)
    def prioritized(*args, **kwargs):
        with shared.priority():
            return func(*args, **kwargs)
    return prioritized
