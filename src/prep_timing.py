"""Optional, one-attempt timings. Only the owner talks to the existing monitor."""
import os
import time
from contextvars import ContextVar
from uuid import uuid4

_clock = time.perf_counter_ns
_kernel = ContextVar('scheduled_core', default=None)
_writer = ContextVar('scheduled_writer', default=None)
FIELDS = frozenset(('seq epoch pid lanes waiting active preparing ready bytes room rows '
                    'physical commit pending oldest_ns reserved dropped ns cpu_ns queue_ns lock_ns hold_ns commit_ns').split())
STAGES = frozenset(('eligible prepare_start read_start parsed grouped read_done normalize_done input_saved ready submitted '
                    'worker_enter core_start core_end worker_exit future_done collected save_start '
                    'saved failed limit_change wait_reason db end start grant').split())
CODES = frozenset('active excel shadow snapshot mixed memory slot cancelled pool input result original dual single other'.split())


def clean(row):
    from performance_log import numbers
    key, stage = row.get('attempt'), row.get('stage')
    if (not isinstance(key, str) or len(key) != 12 or any(c not in '0123456789abcdef' for c in key)
            or not isinstance(stage, str) or stage not in STAGES):
        return None
    code = row.get('code')
    return dict(attempt=key, stage=stage, code=code if isinstance(code,str) and code in CODES else 'other',
                **numbers(row,FIELDS))


def core():
    stamps = _kernel.get()
    if stamps is not None and len(stamps) < 2:
        stamps.append((_clock(), time.process_time_ns()))


def timed_store(*args):
    from prep_payload import calculate as calculate_store
    marks = []
    token = _kernel.set(marks)
    try:
        enter = _clock()
        result = calculate_store(*args)
        return result, (os.getpid(), enter, marks, _clock())
    finally:
        _kernel.reset(token)


def db_done(start,turn,locked,commit,end):
    owner = _writer.get()
    if owner:
        trace, store, side = owner
        trace.event(store,'db',code=side,queue_ns=turn-start,lock_ns=locked-turn,
                    hold_ns=end-locked,commit_ns=end-commit)


class Trace:
    def __init__(self, folder, epoch, stores):
        self.ids = {s:i for i,s in enumerate(stores,1)}
        self.epoch = epoch
        self.key = uuid4().hex[:12]
        self.detail = False
        self.started = self.first = self.last = None
        self.done = {}
        try:
            (folder/'prep-trace.once').unlink()
            self.detail = True
        except OSError:
            pass

    def event(self,store,stage,*,ns=None,code='other',**values):
        try:
            if not self.detail and stage not in ('start','end','failed','saved','prepare_start'):
                return
            if stage == 'prepare_start' and self.started is None:
                self.started = _clock()
                self.event(None,'start',ns=self.started)
            if not self.detail and stage=='prepare_start':
                return
            if stage=='saved':
                self.last = _clock()
                ns = self.last
                already = self.first is not None
                self.first = self.first or ns
                if not self.detail and already:
                    # Last save is retained separately by finish().
                    return
            import performance_log
            monitor = performance_log._current
            if monitor:
                data = clean(dict(stage=stage,attempt=self.key,seq=self.ids.get(store,0),
                                  epoch=self.epoch,ns=ns if ns is not None else _clock(),code=code,
                                  dropped=monitor.dropped+monitor.write_errors,**values))
                if data:
                    monitor.emit('scheduled.timing',**data)
        except Exception:
            pass

    def submit(self, pool, fn, store, *args):
        self.event(store,'submitted')
        if not self.detail and args and isinstance(args[0],dict) and '_pinned_input' in args[0]:
            from prep_payload import calculate
            fn=calculate
        future = pool.submit(timed_store if self.detail else fn, *args)
        if self.detail:
            future.add_done_callback(lambda _: self.done.__setitem__(store,_clock()))
        return future

    def result(self, store, future):
        collected = _clock()
        if not self.detail:
            return future.result()
        result,(pid,enter,marks,exit_ns) = future.result()
        self.event(store,'worker_enter',pid=pid,ns=enter)
        for stage,(ns,cpu) in zip(('core_start','core_end'),marks):
            self.event(store,stage,pid=pid,ns=ns,cpu_ns=cpu)
        self.event(store,'worker_exit',pid=pid,ns=exit_ns)
        if store in self.done:
            self.event(store,'future_done',ns=self.done.pop(store))
        self.event(store,'collected',ns=collected)
        return result

