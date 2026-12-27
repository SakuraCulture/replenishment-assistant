"""Prepare independent, unsent purchase sheets. No platform I/O in workers.

The owner keeps the original per-item login, payment/version, order, admission,
deletion, queue token and component checks. A discarded render has no business
effect or durable command. No submitted, uncertain or previously built item
enters this path.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import uuid

from host_admission import MIB
from io_stages import timed, trace
import local_io_lanes
from runtime_support import checkpoint


@dataclass(frozen=True)
class Input:
    path: str
    position: int
    item_id: str
    head: dict
    expected: dict
    config: dict
    suppliers: dict
    receipt: dict
    contract: Path


@timed
def render(item, cancel):
    from aoxiang_purchase_tasks import prepared_plan
    from aoxiang_purchase_excel import render_in_memory
    from sqlite_write import is_busy
    checkpoint(cancel)
    try:
        plan = prepared_plan(item.path,item.head,item.config,item.suppliers,item.expected,cancel)
        ident='purchase-'+uuid.uuid4().hex
        note='AX_CREATE:'+ident+' 本地单:'+plan['head']['number']
        sheet=render_in_memory(plan,item.receipt,item.contract,note=note,cancel=cancel)
        if len(sheet[1]) > 8*MIB:
            return None
        return ident,plan,sheet
    except sqlite3.Error as exc:
        if is_busy(exc):
            return 'busy'
        raise


def new_only(job):
    if (job.get('kind')!='prepare' or not job.get('daily_preview')
            or job.get('dispatch_keys') is not None or job.get('successor')
            or job.get('automatic') or job.get('backlog_recovery')):
        return False
    rows = job['items']
    if len(rows)<12 or len(set(r.get('item_id') for r in rows))!=len(rows):
        return False
    seen=set()
    for n,r in enumerate(rows):
        head=r.get('head') or {}
        pay=r.get('expected_payment') or {}
        pair=(head.get('oid'),head.get('warehouse'))
        if (r.get('position')!=n or not r.get('item_id') or not all(pair) or pair in seen
                or r.get('state')!='PENDING' or head.get('kind','daily') not in ('normal','daily')
                or not pay.get('version') or not pay.get('digest')
                or any(r.get(k) for k in ('rebuild','attempts','prepare_retries','prior','package','purchase_id',
                                          'submission_started','error','result','previous_error','source_deleted'))):
            return False
        seen.add(pair)
    return True


def requests(path, items, config, suppliers, receipt, contract):
    import work_repository as wr
    for r in items:
        head = r['head']
        with closing(wr.read_connection(path)) as db:
            size=db.execute('SELECT max(length(CAST(payload AS BLOB))) FROM lifecycle_versions '
                            "WHERE oid=? AND revision=? AND warehouse=? AND stage='payment'",
                            (head['oid'],head['revision'],head['warehouse'])).fetchone()[0]
        if not size or size > 8*MIB:
            return  # Give this item and the tail back to the normal serial path.
        limited={k:config[k] for k in ('enabled','configured','account_binding','store_mapping_version')}
        limited['targets']=[t for t in config['targets'] if t.get('buyerWarehouseCode')==head['store']]
        yield (Input(str(path),r['position'],r['item_id'],head,r['expected_payment'],limited,
                     {head['warehouse']:suppliers.get(head['warehouse'])},receipt,contract),
               448*MIB+size*24)


@contextmanager
def window(runner,job):
    owner = None
    if runner.business_path and new_only(job):
        from fulfillment_io_policy import current
        policy=current(runner.business_path)
        lanes=local_io_lanes.width(policy.lanes,len(job['items']))
        if lanes>1 and policy.purchases:
            owner=Window(runner,job,lanes)
    runner.local_window=owner
    try:
        yield
    finally:
        runner.local_window=None
        if owner is not None:
            owner.close()


class Window:
    def __init__(self,runner,job,lanes):
        self.runner=runner
        self.job=job
        self.lanes=lanes
        self.stream=None
        self.finished=False
        self.consumed=-1

    def close(self):
        self.finished=True
        if self.stream is not None:
            self.stream.close()
            self.stream=None

    def take(self,item,configuration,suppliers,receipt):
        if self.finished:
            return None
        n=item['position']
        if n<=self.consumed:
            # A database retry already consumed its speculative workbook.
            # Return to the single-item path with a fresh operation ID.
            self.close()
            return None
        runner=self.runner
        initial=self.job['items'][n]
        if (any(initial.get(k)!=item.get(k) for k in ('head','item_id','expected_payment','key','position'))
                or any(item.get(k) for k in ('rebuild','package','purchase_id','submission_started','result'))):
            self.close()
            raise ValueError('原采购作业内容发生变化，请先核对原任务')
        if self.stream is None:
            contract=runner.component_root/'assets/purchase-import-template-contract.json'
            work=requests(runner.business_path,self.job['items'][n:],configuration,suppliers,receipt,contract)
            self.stream=local_io_lanes.ordered(work,render,self.lanes,'export',runner.cancel,runner.progress,
                                               label='本地预制采购表',retain=True)
        from runtime_support import Cancelled
        while True:
            try:
                entry=next(self.stream,None)
            except Cancelled:
                raise
            except (OSError,sqlite3.Error,RuntimeError,KeyError):
                # A failed local executor made no orders and published no files.
                # Resume preparation of this one unbuilt item by the original path.
                self.close()
                trace('本地预制不可用，降为单路')
                return None
            if entry is None:
                self.close()
                return None
            req,result=entry
            self.consumed=req.position
            if req.position<n:
                continue  # a different item failed a business check in the owner
            if req.position!=n or req.item_id!=item['item_id'] or receipt!=req.receipt:
                self.close()
                raise ValueError('预览模板或原任务发生变化，请在原批重新核对')
            if result.error:
                raise result.error
            if result.value=='busy':
                raise sqlite3.OperationalError('database is locked')
            if result.value is not None:
                trace('核回本地预制采购表',position=n)
            return result.value
