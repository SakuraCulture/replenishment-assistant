"""Coordinate bounded reader/compute reservations across local workbenches.

Only the owner process may use a grant. The OS releases its byte lock even on
an abrupt exit. A second sample NEVER consumes an existing grant. The guard
serializes counter reads, reservations and changes of phase, not the work.
"""
from contextlib import contextmanager
import json
import os
import threading
import time

from catalog_write_lock import FileLockBusy, lock_file
from sqlite_identity import host_folder

MIB = 1 << 20
_guard = threading.RLock()
_owned = {}
_local = threading.local()


def reasons(rows):
    if not rows:
        return ''
    latest = rows[-1]
    if (latest[0] >= 2 or max(latest[1:]) >= 1.5 or
            (max(latest[1:]) >= .35 and sum(max(r[1:]) >= .35 for r in rows[-5:]) >= 3)):
        return '优先完成资料写入，待提交压力回落'
    return ''


def held_intervals(folder, now):
    """Read the tail of recent SQL traces, including native Node writes.
    Compare wall time only to peer wall time. Ignore incomplete trailing lines.
    Never take a SQLite lock or replay data from a trace.
    """
    events = []
    root = folder/'事务时序'
    if not root.exists():
        return events
    for path in root.glob('*.jsonl'):
        try:
            if now - path.stat().st_mtime > 12:
                continue
            with path.open('rb') as f:
                f.seek(max(0, f.seek(0, 2)-12288))
                tail = f.read().splitlines()
        except OSError:
            continue
        for line in reversed(tail):
            try:
                row = json.loads(line)
                end = row['finished_ns'] / 1e9
                if not 0 <= now-end <= 12:
                    continue
                if row['outcome'] != 'commit' or not row.get('changed'):
                    continue
                locked = row['locked_ns']
                turn = row['queue_ns']
                queued = row.get('writer_queued_ns',row.get('submitted_ns',turn))
                events.append((end,(max(0,turn-queued)/1e9,
                                    max(0,locked-turn)/1e9, max(0,end-locked/1e9))))
            except (TypeError, KeyError, ValueError, UnicodeError, OverflowError):
                continue
    return sorted(events)


def pressure(folder):
    # A single long wait, or three slow small commits within the window,
    # suspends new heavy work. Three consistently short writes clear earlier.
    now = time.time()
    sample = getattr(_local,'pressure',None)
    if sample and sample[0]==folder and 0 <= now-sample[1] < .1:
        return sample[2]
    rows = []
    until = 0
    for end, clocks in held_intervals(folder,now):
        rows.append(clocks)
        if reasons(rows):
            until = end+6
        elif len(rows)>=3 and all(max(r)<.15 for r in rows[-3:]):
            until = 0
    blocked = now<until
    _local.pressure = (folder,now,blocked)
    return blocked


def _open(path):
    lock = lock_file(path,None,timeout=0)
    try:
        lock.__enter__()
    except FileLockBusy:
        return None
    return lock


def _slots(parent):
    for f in parent.glob('*.slot'):
        if f not in _owned:
            probe = _open(f)
            if probe:
                probe.__exit__(None,None,None)
                continue
        entry = json.loads(f.with_suffix('.state').read_bytes())
        if (len(entry)!=4 or entry[0] not in ('store','import','export','queued','optional')
                or type(entry[1]) is not int or entry[1]<0):
            raise ValueError('工作名额记录不完整')
        yield f,entry


class Lease:
    def __init__(self, kind):
        self.kind, self.path, self.lock, self.amount = kind, None, None, 0
        self.tight = False
        self.clear_since = None
        self.sample = {}

    def close(self):
        with _guard:
            if self.lock:
                _owned.pop(self.path,None)
                self.lock.__exit__(None,None,None)
                self.lock = self.path = None
                self.amount = 0

    def _publish(self, folder, amount):
        new = not self.lock
        if new:
            for slot in range(128):
                path = folder/f'{slot}.slot'
                if path not in _owned:
                    hold = _open(path)
                    if hold:
                        self.lock, self.path = hold, path
                        _owned[path] = self
                        break
            else:
                raise OSError('等待可用资源名额')
        try:
            data = [self.kind,amount,time.monotonic(),os.getpid()]
            self.path.with_suffix('.state').write_bytes(json.dumps(data).encode())
            self.amount = amount
        except BaseException:
            if new:
                self.close()
            raise

    def reserve(self, amount, system, *, speculative=False, limit=4):
        """Return the wait reason or an empty string. Grow in place without
        giving other work a gap. Already granted memory is never reclaimed by
        sampling. Held until the owner has saved or discarded the result.
        """
        from work_admission import shared
        if amount <= self.amount and self.lock:
            return ''
        if type(amount) is not int or amount<0:
            raise ValueError('内存申请无效')
        # Read the in-process signal before the inter-process lock. Never
        # acquire the Admission mutex while holding a host mutex.
        if self.kind != 'queued':
            reason = shared.pressure()
            if reason:
                return reason
        root = host_folder()
        folder = root/'门店预算'
        with _guard, lock_file(folder/'grants.lock',None,timeout=2,interval=.008):
            if self.kind == 'queued':
                self._publish(folder,amount)
                return ''
            if pressure(root):
                return '优先完成资料写入，待提交压力回落'
            leases = [info for f,info in _slots(folder) if f != self.path]
            pending = [info for info in leases if info[0]=='queued']
            busy = [info for info in leases if info[0]!='queued']
            now = time.monotonic()
            try:
                values = system() or {}
            except (OSError, ValueError, RuntimeError):
                values = {}
            physical = values.get('physical_available_bytes')
            total = values.get('commit_limit_bytes')
            used = values.get('commit_total_bytes')
            commit = None if total is None or used is None else total-used
            known = commit is not None and physical is not None
            held = sum(x[1] for x in busy)
            queued = sum(x[1] for x in pending)
            oldest = max([0]+[now-x[2] for x in pending])
            self.sample = dict(physical=physical,commit=commit,before=held,amount=amount,
                               pending=queued,oldest=oldest,active=len(busy))
            if queued>=179*MIB or oldest>=2:
                return '待写资料较多，等待提交' if queued>=179*MIB else '前序写入等待较久，待提交后接续'
            if not known and (speculative or busy):
                return '资源计数不完整，先单路办理'
            if len(busy)>=limit:
                return '等待在办作业释放名额'
            rooms = []
            if physical is not None:
                rooms.append((physical-1536*MIB,'物理内存'))
            if commit is not None:
                rooms.append((commit-1024*MIB,'提交余量'))
            if rooms and min(rooms)[0]<amount+held:
                self.tight = True
                self.clear_since = None
                return min(rooms)[1]+'不足，等待资源恢复'
            if self.tight:
                if self.clear_since is None:
                    self.clear_since = now
                if now-self.clear_since<.6:
                    return '资源恢复观察中'
                self.tight = False
            self._publish(folder,amount)
            return ''


@contextmanager
def pending(amount):
    """Publishing pressure is advisory. Never prevent a ready commit."""
    lease = Lease('queued')
    try:
        try:
            lease.reserve(max(int(amount),0),None)
        except (OSError, ValueError, FileLockBusy):
            pass
        yield
    finally:
        lease.close()


@contextmanager
def admitted(kind,amount,cancel,progress):
    from runtime_support import checkpoint
    from work_memory import snapshot
    lease = Lease(kind)
    last = None
    try:
        while True:
            checkpoint(cancel)
            why = lease.reserve(amount,snapshot)
            if not why:
                break
            if why != last:
                progress('等待资源 · '+why)
                last = why
            time.sleep(.2)
        yield lease
    finally:
        lease.close()
