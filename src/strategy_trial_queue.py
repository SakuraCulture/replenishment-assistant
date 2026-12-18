"""One cancellable batch of read-only calculations, pinned to a strategy draft."""
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from threading import Event
from time import monotonic, time
from uuid import uuid4
import multiprocessing

from runtime_support import Cancelled
from strategy_trial_store import remember, signature, ACTIVE, LOCK
from strategy_trial_worker import execute
from work_admission import lanes, shared, MIB
from worker_diagnostics import prepare_pool_worker


class TrialProgress:
    def __init__(self,job,home,session,stores,keys):
        self.uid,self.rev,self.home=job.uid,job.rev,home
        self.session=session
        self.gen=session.generation if session else uuid4().hex
        self.pause=session.pause if session else Event()
        self.states={s:'queued' for s in stores}
        self.reasons={}
        self.pins=set()
        self.keys={}
        self.plan=signature(job.day,job.uid,job.rev,keys)
        self.started=self.last=self.progress=monotonic()
        self.last_write=0
        self.waiting=''
        self.persist('running',starting=True)

    def pin(self,r,inventory):
        self.pins.update([r['base'],r['future'],r['key']])
        if inventory:
            self.pins.add(inventory)
        self.keys[r['store']]=(r['base'],r['future'],r['head']['settings_fields'])

    def snapshot(self):
        counts=dict(Counter(self.states.values()))
        completed=counts.get('reused',0)+counts.get('computed',0)
        return dict(total=len(self.states),done=completed,counts=counts,states=self.states.copy(),
                    reasons=self.reasons.copy(),wait=self.waiting,elapsed=round(monotonic()-self.started,3),
                    idle=round(monotonic()-self.progress,3),paused=self.pause.is_set())

    def persist(self,state='running',*,starting=False):
        snap=self.snapshot()
        if self.session:
            self.session.update(snap)
        if self.last_write and monotonic()-self.last_write < .55 and state=='running':
            return
        remember(self.home,self.uid,self.gen,starting=starting,plan=self.plan,rev=self.rev,
                 keys=self.keys,state=state,pins=sorted(self.pins),**snap)
        self.last_write=monotonic()

    def set(self,s,state,reason=''):
        self.states[s]=state
        if reason:
            self.reasons[s]=reason
        self.progress=monotonic()
        self.persist()

    def waiting_for(self,reason):
        self.waiting=reason
        if monotonic()-self.last>=.3:
            self.last=monotonic()
            self.persist()

    def finish(self):
        self.waiting=''
        self.persist('paused' if self.pause.is_set() and 'queued' in self.states.values() else 'finished')


def dispatch(requests,tracker,cancel,prepare,done,fail):
    if not requests:
        return
    pending=deque(requests.values())
    active={}
    big=any(r['length']>=2000 for r in pending)
    count=min(lanes(),len(requests)) if big else 1
    pool=(ProcessPoolExecutor(max_workers=count,mp_context=multiprocessing.get_context('spawn'),
                              initializer=prepare_pool_worker,initargs=(None,)) if big else ThreadPoolExecutor(max_workers=1))
    def cancelled():
        return bool(cancel and cancel.is_set())
    try:
        with pool:
            while pending or active:
                if shared.shutdown:
                    tracker.pause.set()
                if (cancelled() or tracker.pause.is_set()) and not active:
                    break
                while (pending and not tracker.pause.is_set() and not cancelled() and len(active)<count):
                    req=pending[0]
                    ticket=(tracker.gen,req['store'])
                    hint=shared.acquire(ticket,192*MIB+req['length']*64*1024)
                    if hint:
                        tracker.waiting_for(hint)
                        break
                    pending.popleft()
                    tracker.waiting=''
                    s=req['store']
                    try:
                        data=prepare(req)
                        if cancelled() or tracker.pause.is_set():
                            shared.release(ticket)
                            pending.appendleft(req)
                            break
                        tracker.set(s,'running')
                        future=pool.submit(execute,data)
                        active[future]=ticket,req
                    except Exception as exc:
                        shared.release(ticket)
                        fail(s,exc)
                if not active:
                    if pending and not tracker.pause.is_set() and not cancelled():
                        tracker.pause.wait(.2)
                    continue
                finished,_=wait(active,timeout=.2,return_when=FIRST_COMPLETED)
                if not finished:
                    tracker.waiting_for('正在收尾在算门店' if tracker.pause.is_set() else tracker.waiting)
                for future in finished:
                    ticket,req=active.pop(future)
                    try:
                        answer=future.result()
                        if not cancelled():
                            n=len(answer['calls'])
                            done(req,answer,'double' if n==2 else 'proposal' if n else 'revalue')
                    except Exception as exc:
                        if not cancelled():
                            fail(req['store'],exc)
                    finally:
                        shared.release(ticket)
    finally:
        for ticket,_ in active.values():
            shared.release(ticket)
        if cancelled():
            tracker.persist('superseded')


class Trial:
    """Detached from the dialog. No Qt widget, business database writer, or account in a worker."""
    def __init__(self,args,ready):
        self.args,self.ready=args,ready
        self.uid,self.rev=args[0].uid,args[0].rev
        self.generation=uuid4().hex
        self.started=monotonic()
        self.pause=Event()
        self.cancel=Event()
        self.finished=Event()
        self.attached=True
        self.answer=None
        self.error=''
        self.stats={}
        self.timeline=[]

    def update(self,stats):
        self.stats=stats
        item=(stats['counts'],stats['wait'])
        if not self.timeline or self.timeline[-1][1:]!=item:
            self.timeline.append((round(monotonic()-self.started,3),*item))

    def run(self):
        from strategy_analysis import run_review
        with LOCK:
            ACTIVE.add(self.generation)
        try:
            self.answer=run_review(*self.args,self.cancel,exact=True,status=self,ready=self.ready)
        except Cancelled:
            pass
        except Exception as exc:
            self.error=str(exc) or '未能完成整店测算'
        finally:
            self.args=self.ready=None
            with LOCK:
                ACTIVE.discard(self.generation)
            with LOCK:
                if not self.attached:
                    self.answer=None
                self.finished.set()

    def detach(self):
        with LOCK:
            self.attached=False
            if self.finished.is_set():
                self.answer=None

    def attach(self):
        with LOCK:
            if self.finished.is_set() and self.answer is None and not self.error:
                return False
            self.attached=True
            return True

    def launch(self):
        from PySide6.QtCore import QThreadPool
        QThreadPool.globalInstance().start(self.run)
