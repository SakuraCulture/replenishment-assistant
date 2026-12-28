"""Bounded first reads of complete automatic exports. No business or transport client.

One local process per admitted source. Each exits after its single receipt so
no idle executor depends on its parent surviving. A source is either durable
under its prior id or still resumable. The parent never replays a lost reply.
"""
from __future__ import annotations

from collections import deque
import gc
import multiprocessing as mp
from multiprocessing.connection import wait
import time

from runtime_support import Cancelled,checkpoint
from work_admission import MIB,lanes,shared
from .audit import ReviewRequired
from .identity import Event
from .receipts import ax_access,ax_event
from .store import Center
from .workbook import CODEC,PARSER


class _Stop:
    def __init__(self,cancel):
        self.stop=cancel
        self.parent=mp.parent_process()
        self.check_at=0

    def is_set(self):
        if self.stop.is_set():
            return True
        now=time.monotonic()
        if now>=self.check_at and self.parent:
            if not self.parent.is_alive():
                return True
            self.check_at=now+.04
        return False


def _capture(root,owner,event,use,path,cancel,reply):
    from worker_diagnostics import ensure_stderr
    from .readers import check_ax_path
    ensure_stderr()
    # This single-use parser produces many short-lived, acyclic cell records.
    gc.set_threshold(50000,10,10)
    with reply:
        try:
            stop=_Stop(cancel)
            checkpoint(stop)
            center=Center(root)
            if (center.owner!=owner or not isinstance(event,Event) or event.origin!='auto'
                    or event.access.platform!='ax' or not {use,'capture'}<=center.features(event.access)):
                raise ReviewRequired('入库期间来源开关或资料身份发生变化')
            source=check_ax_path(center,event,path)
            ref=center.capture(event,source,cancel=stop)
            msg=(ref['dataset'],'')
        except Cancelled:
            msg=(None,'已停止，沿原导出继续')
        except Exception as exc:
            from .bridge import message
            msg=(None,message(exc))
        try:
            reply.send((*msg,[v[1:] for v in shared.writes]))
        except (BrokenPipeError,EOFError,OSError):
            # The receipt and checkpoint are authoritative even after a disconnect.
            return


def _launch(ctx,center,entry,use,stop):
    receive,reply=ctx.Pipe(duplex=False)
    event,path=entry
    proc=ctx.Process(target=_capture,args=(center.root,center.owner,event,use,path,stop,reply),
                     name='operating-source')
    try:
        proc.start()
    except BaseException:
        receive.close()
        raise
    finally:
        reply.close()
    return proc,receive


def _finish(center,use,active,sentinel):
    proc,pipe,ticket,event=active.pop(sentinel)
    try:
        proc.join()
        try:
            dataset,reason,timings=pipe.recv()
        except (OSError,EOFError):
            dataset,reason,timings=None,'核验进程中断，按原采集号查阅检查点',()
        for values in timings:
            shared.observe(*values)
        if dataset is None or proc.exitcode:
            try:
                # Includes full proof validation, with no new capture.
                ref=center.reference(event,use)
                center.verify(ref,event.access,use)
            except Exception as exc:
                raise ReviewRequired(reason or '原采集尚未完成，请沿用当时回执') from exc
        elif dataset!=event.dataset_id(CODEC,PARSER) or center.reference(event,use)['dataset']!=dataset:
            raise ReviewRequired('原采集与核验回执不匹配')
    finally:
        pipe.close()
        proc.close()
        shared.release(ticket)


def dispatch(center,entries,use,cancel,progress):
    """Use the desktop's existing memory, write pressure and foreground budget."""
    if len(entries)<2 or lanes()==1 or mp.current_process().daemon:
        return
    ctx=mp.get_context('spawn')
    stop=ctx.Event()
    pending=deque(entries)
    active={}
    message=None
    try:
        import performance_log
        with performance_log.begin('operating_data.first_intake'):
            while active or pending:
                checkpoint(cancel)
                if shared.shutdown:
                    raise Cancelled('正在退出，保留原采集检查点')
                while pending and len(active)<lanes():
                    event,path=pending[0]
                    ticket=object()
                    blocked=shared.acquire(ticket,max(192*MIB,20*event.size))
                    if blocked:
                        if shared.formal and not active:
                            # Never make a formal caller wait for itself. Its
                            # ordinary single-input validation remains mandatory.
                            return
                        if message!=blocked:
                            progress('经营资料核验排队 · '+blocked)
                            message=blocked
                        break
                    try:
                        proc,pipe=_launch(ctx,center,(event,path),use,stop)
                        active[proc.sentinel]=(proc,pipe,ticket,event)
                        pending.popleft()
                    except BaseException:
                        shared.release(ticket)
                        raise
                    n=len(entries)-len(pending)-len(active)
                    progress(f'核验已取得原表 · 完成 {n}/{len(entries)}，同时核验 {len(active)} 份')
                    message=None
                if not active:
                    time.sleep(.1)
                    continue
                for handle in wait(list(active),timeout=.1):
                    checkpoint(cancel)
                    _finish(center,use,active,handle)
    finally:
        if active:
            stop.set()
            for proc,pipe,ticket,_ in active.values():
                proc.join()
                pipe.close()
                proc.close()
                shared.release(ticket)


def prepare(root,job,files,use,cancel,progress):
    """Only after the complete ordered manifest has passed file identity checks."""
    if len(files)<2 or not any((item.get('bytes') or 0)>=256*1024 for item in files):
        return
    center=Center.optional(root)
    if not center:
        return
    entries=[]
    from .eligibility import check_receipt, local_authority, no_conflict
    from .bridge import _authorized
    authority=None
    from .readers import check_ax_path
    for item in files:
        checkpoint(cancel)
        access=ax_access(job['command'],job['context'],item['warehouse_code'])
        if not {use,'capture'}<=center.features(access):
            continue
        if authority is None:
            authority=local_authority(root)
        code=item['warehouse_code']
        authority.check(job,code)
        check_receipt(job,job['record']['items'][item['index']],job['context']['day'],code)
        event=ax_event(job,item['index'])
        access.authorize(use)
        path=check_ax_path(center,event,item['file'])
        if not path.is_file():
            continue
        with center.reader() as db:
            no_conflict(db,event.id)
            row=db.execute('SELECT state FROM dataset WHERE id=?',(event.dataset_id(CODEC,PARSER),)).fetchone()
        if (not row or row[0]=='WAITING') and _authorized(center,event,job):
            entries.append((event,path))
    if len(entries)>1:
        for event,_ in entries:
            checkpoint(cancel)
            center.register(event)
        dispatch(center,entries,use,cancel,progress)
