"""Two bounded, read-only scheduled sales preparations. No task or UI in workers."""
import os
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import dataclass
from time import perf_counter_ns,process_time_ns
from runtime_support import Cancelled,checkpoint

_stop = _catalogs = _tables = None


def init_reader_pool(prefix, signal, catalogs=None):
    from worker_diagnostics import prepare_pool_worker
    global _stop,_catalogs,_tables
    prepare_pool_worker(prefix)
    _stop = signal
    _catalogs=catalogs
    _tables=None


@dataclass(frozen=True)
class Request:
    store: str
    root: str
    # An independent immutable description, in original manifest order.
    sources: tuple
    manual: dict | None = None
    effective: int | None = None
    selection: object | None = None


def read_sales(request,*,cancel=None,verified=None):
    from batch_service import group_sales, NoReadableSales
    from file_intake import check_file
    from operating_data.readers import checked
    from pathlib import Path
    import json
    start=perf_counter_ns()
    cpu=process_time_ns()
    if cancel is None:cancel=_stop
    if request.selection is not None and (len(request.sources)!=1 or not request.sources[0][3]):
        raise ValueError(request.store+' · 旧版输入必须沿用原核对依据，未读取替代文件')
    items=[]
    for index,(path,digest,allowed,choice_json) in enumerate(request.sources):
        checkpoint(cancel)
        options=dict(store=request.store,allowed=allowed,expected=digest,cancel=cancel,scheduled_scalars=True)
        if choice_json:
            choice=json.loads(choice_json)
            if request.selection is not None:
                from operating_data.legacy_selection import replay
                item=replay(request,cancel)
            else:
                if verified is not None:
                    options['verified']=verified
                item=checked(index,path,sources={path:choice},root=Path(request.root),**options)
        else:
            item=check_file(index,path,**options)
        if item['report']['error']:
            raise ValueError(f"{request.store} · {Path(path).name}：{item['report']['error']}")
        if choice_json and (choice['mode']!='active' or item['report'].get('operating')!=choice):
            raise ValueError(request.store+' · 门店原经营版本核对失败，请恢复原资料')
        items.append(item)
    parsed=perf_counter_ns()
    checkpoint(cancel)
    try:
        grouped=group_sales(items,{},True)
    except NoReadableSales as exc:
        # The UI exception includes original file objects and a custom constructor.
        raise ValueError(str(exc)) from None
    if request.selection is not None:
        from operating_data.legacy_selection import reconcile
        reconcile(request,grouped)
    if request.effective is not None and (grouped['conflicts'] or
            set(grouped['stores'])!={request.store} or len(grouped['selected'])!=request.effective):
        raise ValueError(request.store+' · 去重后商品数与版本索引不一致，请核对原资料')
    # Drop all unselected source rows before queue serialization starts.
    items.clear()
    item=None
    checkpoint(cancel)
    return grouped,(os.getpid(),start,parsed,perf_counter_ns(),process_time_ns()-cpu)


def prepare(request):
    global _tables
    grouped,times=read_sales(request)
    if not _catalogs or grouped['conflicts'] or not grouped['selected']:
        return grouped,times
    if _tables is None:
        from warehouse_catalog import product_table,validate
        _tables={w:product_table(w,validate(c)) for w,c in _catalogs.items()}
    from prep_payload import project
    return project(request,grouped,_catalogs,_tables,_stop),times


class Window:
    """Only the scheduler mutates this window. At most two pending stores."""
    def __init__(self, inputs, executor, stop, workers, capacity):
        self.inputs=inputs
        self.executor=executor
        self.stop=stop
        self.workers=workers
        self.capacity=capacity
        self.futures={}
        self.trace=inputs.timing

    def __enter__(self):
        return self

    def __exit__(self,*exc):
        self.discard()

    def discard(self):
        if self.futures:
            self.stop.set()
            running=[f for f,_ in self.futures.values() if not f.cancel()]
            if running:
                wait(running)
            for code in self.futures:
                self.capacity.done(code)
            self.futures.clear()
            self.stop.clear()

    def level(self,store,active):
        ready=sum(f.done() for f,_ in self.futures.values())
        self.trace.event(store,'limit_change',lanes=self.workers,active=len(active),
                         preparing=len(self.futures)-ready,ready=ready,bytes=sum(n for _,n in self.futures.values()),
                         code=self.inputs.dispatch_mode)

    def prepare(self,pending,active,drain):
        from itertools import islice
        head=pending[0][0]
        for code,_ in islice(pending,2):
            if code in self.futures:
                continue
            amount=self.inputs.prepare_bytes(code)
            if not amount or len(active)+len(self.futures)>=self.workers:
                break
            # Both kinds of work share the same pool. A read can take the
            # fourth slot after the first ready input has been submitted.
            request=self.inputs.description(code)
            if request is None:
                break
            if not self.capacity.allow_read(code,head):
                break
            if not self.inputs.valid(code):
                raise Cancelled('本次已停止')
            self.trace.event(code,'prepare_start')
            future=self.executor.submit(prepare,request)
            self.futures[code]=(future,amount)
            self.level(code,active)
        if head not in self.futures:
            return self.inputs(head)
        future,_=self.futures[head]
        while not future.done():
            wait((*active,future),timeout=.2,return_when=FIRST_COMPLETED)
            drain()
            if not self.inputs.valid(head):
                raise Cancelled('本次已停止')
        drain()
        if not self.inputs.valid(head):
            raise Cancelled('本次已停止')
        grouped,times=future.result()
        pid,start,parsed,end,cpu=times
        self.trace.event(head,'read_start',ns=start,pid=pid)
        self.trace.event(head,'parsed',ns=parsed,pid=pid)
        self.trace.event(head,'grouped',ns=end,pid=pid,cpu_ns=cpu)
        del self.futures[head]
        self.level(head,active)
        return self.inputs(head,grouped=grouped)
