"""Only independent, local work runs here. The owner publishes in input order."""
from collections import deque
from contextvars import ContextVar
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import gc
import multiprocessing
import os
import time

from host_admission import FileLockBusy, Lease
from io_stages import trace
from runtime_support import Cancelled, checkpoint
from work_memory import snapshot

_stop = None
_grant = ContextVar('local_io_grant', default=None)


def granted(kind):
    return _grant.get() == kind


def _child_start(stop):
    global _stop
    _stop = stop


@dataclass
class Outcome:
    value: object = None
    error: Exception | None = None


def _run(fn, request, cancel, kind):
    checkpoint(cancel)
    token = _grant.set(kind)
    try:
        return Outcome(fn(request, cancel))
    except Cancelled:
        raise
    except Exception as exc:
        # Do not transport a live exception (it may own a workbook, a connection,
        # a traceback retaining input rows, or a non-picklable platform handle).
        if isinstance(exc, PermissionError):
            return Outcome(error=PermissionError(str(exc)))
        if isinstance(exc, OSError):
            return Outcome(error=OSError(exc.errno, str(exc)))
        return Outcome(error=RuntimeError(str(exc) or type(exc).__name__))
    finally:
        _grant.reset(token)
        # Workbooks have cycles. Finish using the grant before returning it.
        gc.collect()


def _child(fn, request, kind):
    return _run(fn, request, _stop, kind)


def width(lanes, count, *, threshold=6):
    if count < threshold or multiprocessing.current_process().daemon:
        return 1
    return min(lanes or 4, 4, max(1, os.cpu_count() or 1), count)


def ordered(work, process, lanes, kind, cancel, progress, *, label, started=None, retain=False):
    """Work yields (descriptor, reservation bytes). No full batch queued.

    The owner must consume/close this iterator inside a finally/closing block.
    No worker gets another grant while still holding a prior task's lease.
    """
    if lanes not in (1, 2, 3, 4) or kind not in ('import', 'export'):
        raise ValueError('本地处理范围有误')
    slots = deque()
    source = iter(work)
    pool = stop = None
    last = current = None
    exhausted = False
    if lanes > 1:
        ctx = multiprocessing.get_context('spawn')
        stop = ctx.Event()
        pool = ProcessPoolExecutor(lanes, mp_context=ctx, initializer=_child_start, initargs=(stop,))
    try:
        while True:
            checkpoint(cancel)
            while len(slots) < lanes and not exhausted:
                if current is None:
                    current = next(source, None)
                    if current is None:
                        exhausted = True
                        break
                item, amount = current
                lease = Lease(kind)
                try:
                    try:
                        why = lease.reserve(amount, snapshot, speculative=bool(slots))
                    except FileLockBusy:
                        why = '其他作业正在分配资源'
                    if why:
                        if slots:
                            break
                        if last != why:
                            progress('等待本机资源 · ' + why)
                            trace(label+'等待资源', reason=why, requested=lanes)
                            last = why
                        time.sleep(.15)
                        checkpoint(cancel)
                        continue
                    last = None
                    if started:
                        started(item)
                    trace(label+'已放行', requested=lanes, outstanding=len(slots)+1, reserved=amount,
                          physical=lease.sample.get('physical'), commit=lease.sample.get('commit'))
                    future = pool.submit(_child, process, item, kind) if pool else None
                    slots.append((item, lease, future))
                    lease = current = None
                finally:
                    if lease is not None:
                        lease.close()
            if not slots:
                break
            item, lease, future = slots[0]
            if future is None:
                outcome = _run(process, item, cancel, kind)
            else:
                while not future.done():
                    checkpoint(cancel)
                    time.sleep(.025)
                outcome = future.result()
            checkpoint(cancel)
            # A file descriptor may be released immediately. In-memory rows
            # and workbooks keep their reservation through serial publication.
            slots.popleft()
            try:
                if not retain:
                    lease.close()
                yield item, outcome
            finally:
                if retain:
                    lease.close()
                del outcome, future
    finally:
        if stop is not None:
            stop.set()
        try:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
        finally:
            for _, lease, _ in slots:
                lease.close()
