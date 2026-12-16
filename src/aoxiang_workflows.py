"""Small persistent local workflow queue. No browser or original business-table writes."""
import copy
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager,closing
from pathlib import Path

from aoxiang_jobs import encoded
from aoxiang_preview_scope import MAX_ORDERS, existing_tasks
from workbench_writer import WORKFLOW_TABLES, connect as writer

HEAD_FIELDS = ('oid', 'day', 'store', 'name', 'warehouse', 'number', 'revision', 'current_revision', 'digest', 'visibility_token')
ACTIVE = ('QUEUED', 'RUNNING', 'YIELDED', 'PAUSED')
DONE_ITEM = ('PREPARED', 'BOUND', 'OBSERVED', 'SYNCED', 'VOIDED', 'REVIEW', 'FAILED', 'SKIPPED')


def _purchase_id(item):
    error = item.get('error') or {}
    reserved = (error.get('details') or {}).get('id') if error.get('code')=='PURCHASE_ALREADY_RESERVED' else None
    return reserved or item.get('purchase_id') or (item.get('package') or {}).get('id')


def _scope(item):
    basis = item.get('head') or item.get('basis') or {}
    return basis.get('oid'), basis.get('warehouse')


def rebuild_references(db, batch_id, selected):
    """Index related jobs once per selection, including scheduled original POs."""
    ids = {_scope(i): set() for i in selected}
    running, related = set(), []
    for item in selected:
        if pid := _purchase_id(item):
            ids[_scope(item)].add(pid)
    for row in db.execute('SELECT payload FROM ax_schedules'):
        schedule = json.loads(row[0])
        if (key := _scope(schedule)) in ids:
            ids[key].add(schedule['id'])
    for row in db.execute("SELECT payload FROM ax_workflows WHERE id<>?", (batch_id,)):
        job = json.loads(row[0])
        if job['kind'] not in ('prepare', 'upload'):
            continue
        matching = [i for i in job['items'] if _scope(i) in ids and not i.get('rebuild_to')]
        if not matching:
            continue
        related.append((job, matching))
        for item in matching:
            key = _scope(item)
            if job['state'] == 'RUNNING':
                running.add(key)
            if pid := _purchase_id(item):
                ids[key].add(pid)
    return ids, running, related


class Workflows:
    def __init__(self, folder, *, clock=time.time, business_path=None):
        self.folder = Path(folder)
        self.path = self.folder / 'workflows.sqlite3'
        self.clock = clock
        self.business_path=business_path

    @contextmanager
    def db(self, write=False, *, timeout=10):
        self.folder.mkdir(parents=True, exist_ok=True)
        db = writer(self.path,timeout=timeout,create=True,workflow=True) if write else sqlite3.connect(self.path,timeout=timeout)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = WORKFLOW_TABLES
            if not tables:
                if not write:
                    db.execute('BEGIN IMMEDIATE')
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables:
                    db.execute('CREATE TABLE ax_workflows(id TEXT PRIMARY KEY,state TEXT NOT NULL,payload TEXT NOT NULL)')
                    db.execute('CREATE TABLE ax_workflow_events(id TEXT NOT NULL,sequence INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(id,sequence))')
                    db.execute('CREATE TABLE ax_schedules(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
                    db.execute('CREATE TABLE ax_workflow_meta(version INTEGER NOT NULL)')
                    db.execute('INSERT INTO ax_workflow_meta VALUES(1)')
                    db.execute('CREATE INDEX ax_workflow_state ON ax_workflows(state)')
                elif tables != required:
                    raise ValueError('翱象批次队列初始化冲突，请核对原记录')
                if not write:
                    db.commit()
            elif tables != required or db.execute('SELECT version FROM ax_workflow_meta').fetchone()[0] != 1:
                raise ValueError('翱象批次队列结构缺失或不兼容，不能重建后重派任务')
            yield db
            if write:
                db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _get(self, db, id):
        row = db.execute('SELECT payload FROM ax_workflows WHERE id=?', (id,)).fetchone()
        if not row:
            from deletion_barrier import SourceDeleted
            raise SourceDeleted('原翱象批次已删除；不接受旧任务回写')
        job=json.loads(row[0])
        for item in job['items']:
            if 'item_id' not in item:
                basis=item.get('head') or item.get('basis') or {}
                item['item_id']=uuid.uuid5(uuid.NAMESPACE_URL,id+'|'+item['key']+'|'+str(basis.get('oid'))).hex
        return job

    def get(self, id):
        with self.db() as db:
            return self._get(db, id)

    def list(self, limit=100):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM ax_workflows WHERE rowid IN (SELECT rowid FROM ax_workflows ORDER BY rowid DESC LIMIT ?) OR state IN (?,?,?,?) ORDER BY rowid', (limit, *ACTIVE))]

    def authorized_keys(self, prepared_id):
        with self.db() as db:
            return self._authorized_keys(db, prepared_id)

    @staticmethod
    def _authorized_keys(db, prepared_id):
        return {key for (key,) in db.execute("""SELECT json_extract(item.value,'$.key')
            FROM ax_workflows, json_each(payload,'$.items') AS item
            WHERE json_extract(payload,'$.prepared_id')=?""", (prepared_id,))}

    def original_upload(self, prepared_id, key):
        """Resolve a single historical authorization, including batches outside the UI page."""
        if not prepared_id or not key:
            raise ValueError('缺少原预览或仓单号，请按原单核对。')
        with self.db() as db:
            rows = db.execute("""SELECT DISTINCT w.id FROM ax_workflows w, json_each(w.payload,'$.items') AS i
                WHERE json_extract(w.payload,'$.kind')='upload'
                  AND json_extract(w.payload,'$.prepared_id')=?
                  AND json_extract(i.value,'$.key')=? LIMIT 2""", (prepared_id,key)).fetchall()
        if len(rows)!=1:
            raise ValueError('没有唯一对应的上传批次，请按仓单号核实原记录。未另建采购。')
        return rows[0][0]

    def next_queued(self, *, timeout=10):
        with self.db(timeout=timeout) as db:
            for row in db.execute("SELECT payload FROM ax_workflows WHERE state IN ('QUEUED','YIELDED') ORDER BY rowid"):
                job=json.loads(row[0])
                if job.get('next_poll_at',0)<=self.clock():return job
            return None

    def _save(self, db, job, event, *, item_id=None):
        for item in job['items']:
            if 'item_id' not in item:
                basis=item.get('head') or item.get('basis') or {}
                item['item_id']=uuid.uuid5(uuid.NAMESPACE_URL,job['id']+'|'+item['key']+'|'+str(basis.get('oid'))).hex
            if (job['kind']=='upload' and item_id == item['item_id'] and item['state']=='BOUND'
                    and job.get('follow_receipts') and not item.get('receipt_watch')):
                self._watch_bound(db, item)
        job = {**job, 'sequence': job.get('sequence', 0) + 1, 'updated_at': self.clock()}
        db.execute('INSERT INTO ax_workflows VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,payload=excluded.payload', (job['id'], job['state'], encoded(job)))
        db.execute('INSERT INTO ax_workflow_events VALUES(?,?,?)', (job['id'], job['sequence'], encoded({'at': job['updated_at'], 'event': event, 'state': job['state'], 'message': job.get('message'),'item_id':item_id})))
        return job

    def _watch_bound(self, db, item):
        """Register the exact verified PO in the same transaction as its binding."""
        basis = item.get('receipt_basis')
        binding = (item.get('result') or {}).get('binding') or {}
        po = binding.get('orderId')
        purchase = (item.get('package') or {}).get('id')
        if not basis or not po or not purchase or binding.get('status') == '已作废' or item.get('error'):
            return
        now = self.clock()
        schedule = dict(id=purchase, basis=basis, order_id=po, enabled=True, automation_paused=False,
                        terminal=False, final_pending=False, failures=0, active_job=None, created_at=now,
                        updated_at=now, interval_seconds=3600, next_at=now,
                        display_name=item['head'].get('name'), source='daily-bound')
        # A later verification must never override a pause, retirement or
        # terminal acknowledgement, nor transfer an existing watch to a new PO.
        created = db.execute('INSERT OR IGNORE INTO ax_schedules VALUES(?,?)',
                             (purchase,encoded(schedule))).rowcount
        item['receipt_watch'] = 'created' if created else 'retained'

    def _new(self, db, kind, items, **kw):
        if not items or len(items) > MAX_ORDERS:
            raise ValueError('每批请选择1至256张明确仓单')
        keys = [i['key'] for i in items]
        if len(set(keys)) != len(keys):
            raise ValueError('同批次订单重复')
        for row in db.execute('SELECT payload FROM ax_workflows WHERE state IN (?,?,?,?)', ACTIVE):
            old = json.loads(row[0])
            if old['kind'] == kind and set(keys) & {i['key'] for i in old['items'] if i['state'] not in DONE_ITEM}:
                raise ValueError('所选订单已有未完成同类作业，请继续原批次：' + old['id'])
        job = {'id': 'axbatch-' + uuid.uuid4().hex, 'kind': kind, 'created_at': self.clock(), 'state': 'QUEUED',
               'sequence': 0, 'items': [{**copy.deepcopy(i), 'position': n, 'state': 'PENDING', 'error': None} for n, i in enumerate(items)], **kw}
        return self._save(db, job, 'QUEUED')

    def prepare(self, heads, *, payments=None):
        if self.business_path:
            from platform_order_scope import require_single
            require_single(self.business_path,heads)
        items = []
        for h in heads:
            head = {k: copy.deepcopy(h[k]) for k in HEAD_FIELDS}
            if h.get('kind')=='material':head['kind']='material'
            if h['warehouse'] not in ('山东仓', '河北仓') or h.get('deleted'):
                raise ValueError('只能准备有效且明确供货仓的订单')
            item = {'key': h['number'], 'head': head}
            if payments is not None:
                item['expected_payment'] = copy.deepcopy(payments[h['number']])
                if 'execution_epoch' in h:
                    head['execution_epoch'] = h['execution_epoch']
            items.append(item)
        with self.db(True) as db:
            if self.business_path:
                from aoxiang_order_guard import require_orders
                require_orders(self.business_path,items)
                if payments is not None and existing_tasks(self.business_path, self.folder, heads, db=db):
                    raise ValueError('所选仓单已有原采购任务，请刷新并继续原批次。')
            daily = False
            if self.business_path and payments:
                from platform_order_scope import groups
                daily = set(groups(self.business_path, heads)) == {'normal_model'}
            return self._new(db, 'prepare', items, daily_preview=daily)

    def upload(self, prepared_id, positions, expected_sequence, *, max_inflight=None, follow_receipts=False):
        # Keep the old keyword callable by existing integrations, but a positive
        # legacy value no longer limits how many accepted jobs may wait online.
        if max_inflight is not None and (type(max_inflight) is not int or max_inflight<1):
            raise ValueError('旧版平台并发参数无效')
        with self.db(True) as db:
            original = self._get(db, prepared_id)
            scoped_pause=(original['state']=='PAUSED' and 'dispatch_keys' in original and not any(
                i['key'] in original['dispatch_keys'] and i['state'] not in DONE_ITEM for i in original['items']))
            if original['kind'] != 'prepare' or original['sequence'] != expected_sequence or (original['state'] in ACTIVE and not scoped_pause):
                raise ValueError('采购预览已变化或尚未停止，请重新核对')
            if not positions or positions != sorted(set(positions)) or any(n < 0 or n >= len(original['items']) for n in positions):
                raise ValueError('待上传范围或顺序无效')
            items = [copy.deepcopy(original['items'][n]) for n in positions]
            if any(i['state'] != 'PREPARED' or not i.get('package') for i in items):
                raise ValueError('仅可确认已成功生成预览的仓单')
            for row in db.execute('SELECT payload FROM ax_workflows ORDER BY rowid'):
                old = json.loads(row[0])
                if old.get('prepared_id') == prepared_id:
                    previous = [i['key'] for i in old['items']]
                    current = [i['key'] for i in items]
                    if previous == current:
                        while old.get('successor'):
                            old = self._get(db, old['successor'])
                        if old['state']=='CANCELLED':
                            return self._recover_original(db,old,include_cancelled=True)
                        return old
                    if set(previous) & set(current):
                        raise ValueError('部分预览已确认上传，请继续原上传批次；剩余单据须单独选择')
            if self.business_path:
                from aoxiang_payment_preflight import preflight_payment
                for item in items:
                    if item.get('expected_payment'):
                        preflight_payment(self.business_path, item['head'], expected=item['expected_payment'],
                                          require_quantity=True)
            if follow_receipts:
                if not original.get('daily_preview') or not self.business_path:
                    raise ValueError('只可对本次已核对的日常采购启用自动同步')
                from daily_purchase_continuity import monitor_basis
                for item in items:
                    item['receipt_basis'] = monitor_basis(item)
            return self._new(db, 'upload', items, prepared_id=prepared_id, confirmed_sequence=expected_sequence,
                             upload_policy='submit_all_then_observe',max_inflight=None, follow_receipts=bool(follow_receipts))

    def rebuild_selected(self,id,keys,expected_sequence,heads,*,unsubmitted=False):
        """Durable explicit replacement plan; never silently repeats an upload."""
        from aoxiang_workflow_state import reconcile
        from aoxiang_rebuild_guard import require_rebuildable, MESSAGE
        with self.db(True) as db:
            old=self._get(db,id)
            if old['kind'] not in ('prepare','upload'):raise ValueError('仅采购准备或上传任务可重建')
            if old['state']=='RUNNING':raise ValueError('请先停止所选原任务并等待当前动作安全退出')
            selected=[i for i in old['items'] if i['key'] in keys]
            if not keys or len(set(keys))!=len(keys) or len(selected)!=len(keys):raise ValueError('所选任务范围已变化')
            if unsubmitted and (old['kind'] != 'prepare' or set(keys) & self._authorized_keys(db,id)
                                or old['state'] in ('CANCELLED','PAUSED')
                                or any(i['state'] not in ('PREPARED','FAILED','REVIEW','PENDING')
                                       or i.get('submission_started') or i.get('ended_locally') for i in selected)):
                raise ValueError('原预览已有授权或状态已变化，请核对原任务。')
            successors={i.get('rebuild_to') for i in selected}
            if len(successors)==1 and None not in successors:
                require_rebuildable(self.folder,self.business_path,{p for i in selected if (p:=_purchase_id(i))},set())
                return self._get(db,next(iter(successors)))
            if any(successors):raise ValueError('部分所选任务已有后继预览，请分别打开后继批次；未改变任何任务')
            if old['sequence']!=expected_sequence:raise ValueError('原任务状态已变化，请刷新后确认')
            fresh={(h['oid'],h['warehouse']):h for h in heads};items=[]
            for item in selected:
                basis=item.get('head') or item.get('basis') or {}
                h=fresh.get((basis.get('oid'),basis.get('warehouse')))
                if not h or any(h[k]!=basis.get(k) for k in ('number','store','warehouse')):raise ValueError('原仓单已删除或身份不符，不能按同名新单重建')
                purchase_id=_purchase_id(item)
                if not purchase_id and (item.get('submission_started') or item['state'] in ('ACCEPTED','BOUND')
                                        or (item.get('error') or {}).get('code')=='SUBMISSION_UNKNOWN'):
                    raise ValueError(MESSAGE)
                items.append({'key':h['number'],'head':{k:copy.deepcopy(h[k]) for k in HEAD_FIELDS},
                              'rebuild':{'operation_id':uuid.uuid4().hex,'purchase_id':purchase_id,'batch_id':id,'item_id':item['item_id']}})
                if unsubmitted:
                    items[-1]['rebuild']['unsubmitted_only']=True
                if h.get('preview_payment'):
                    items[-1]['expected_payment'] = copy.deepcopy(h['preview_payment'])
                    if h.get('execution_epoch'):
                        items[-1]['head']['execution_epoch'] = h['execution_epoch']
            if self.business_path:
                from aoxiang_order_guard import require_orders
                require_orders(self.business_path,items)
            scopes={(i['head']['oid'],i['head']['warehouse']) for i in items};related=[]
            refs, running, jobs = rebuild_references(db, id, selected)
            if running:
                raise ValueError('所选仓单仍有原动作运行，请等待安全退出')
            prior_ids = set().union(*refs.values())
            require_rebuildable(self.folder,self.business_path,prior_ids,scopes,current_heads=fresh,references=refs)
            for job, matching in jobs:
                for i in matching:
                    i.update(state='SKIPPED',rebuild_pending=True)
                job['execution_token']=uuid.uuid4().hex
                if not any(i['state'] in ('PENDING','ACCEPTED') for i in job['items']):job=reconcile({**job,'state':'COMPLETED'})
                self._save(db,job,'REBUILD_ENDED_RELATED_ITEMS');related.append(job['id'])
            for item in selected:item.update(state='SKIPPED',rebuild_pending=True)
            old['execution_token']=uuid.uuid4().hex
            if not any(i['state'] in ('PENDING','RUNNING','ACCEPTED') for i in old['items']):old=reconcile({**old,'state':'COMPLETED'})
            self._save(db,old,'REBUILD_REQUESTED')
            new=self._new(db,'prepare',items,rebuild_from=id,
                          daily_preview=bool(old.get('daily_preview') and unsubmitted))
            old=self._get(db,id)
            for item in old['items']:
                if item['key'] in keys:item['rebuild_to']=new['id']
            self._save(db,old,'LINKED_REBUILD')
            for related_id in related:
                j=self._get(db,related_id)
                for i in j['items']:
                    b=i.get('head') or i.get('basis') or {}
                    if i.get('rebuild_pending') and (b.get('oid'),b.get('warehouse')) in scopes:i['rebuild_to']=new['id']
                self._save(db,j,'LINKED_REBUILD')
            return new

    def receipt(self, records):
        if any(r.get('receipt_terminal') or (r.get('receipt_summary') or {}).get('status')=='已作废' for r in records):
            raise ValueError('已完成或已作废采购单不能加入常规同步；请在原订单查看实收待办或作废后的待处理事实')
        items = [{'key': r['id'], 'purchase_id': r['id'], 'basis': copy.deepcopy(r['basis']), 'display_name': r.get('target', {}).get('displayName'), 'order_id': r['binding']['orderId']} for r in records]
        with self.db(True) as db:
            if self.business_path:
                from aoxiang_receipt_scope import require
                require(self.business_path,items)
            return self._new(db, 'receipt', items)

    def continue_receipts(self, records):
        """Reuse the active read, resume only selected paused items, queue new ones once."""
        if not records or len(records)>MAX_ORDERS:
            raise ValueError('每批请选择1至256张明确采购单')
        requested={}
        for r in records:
            if (r.get('receipt_terminal') and not r.get('final_only') or
                    (r.get('receipt_summary') or {}).get('status')=='已作废' or
                    r.get('receipt_state') in ('SYNCED','VOIDED','VOIDED_REVIEW') or
                    (r.get('binding') or {}).get('status')=='已作废'):
                raise ValueError('已作废或已登记的原采购不重复同步，请刷新列表')
            key=r['id']
            if key in requested:raise ValueError('同批次采购重复，请核对原单')
            requested[key]=dict(key=key,purchase_id=key,basis=copy.deepcopy(r['basis']),
                                display_name=(r.get('target') or {}).get('displayName'),
                                order_id=r['binding']['orderId'],receipt_since=r.get('receipt_sequence'))
        with self.db(True) as db:
            if self.business_path:
                from aoxiang_receipt_scope import require
                require(self.business_path,list(requested.values()))
            hits=[]
            for row in db.execute('SELECT payload FROM ax_workflows WHERE state IN (?,?,?,?)',ACTIVE).fetchall():
                j=json.loads(row[0])
                if j['kind']!='receipt':continue
                matching=[]
                for i in j['items']:
                    v=requested.get(i['key'])
                    if not v or i['state'] in DONE_ITEM:continue
                    if any(i.get(k)!=v[k] for k in ('purchase_id','order_id','basis')):
                        raise ValueError('原同步绑定已变化，请刷新并核对原采购')
                    matching.append(i['key'])
                if not matching:continue
                if j['state']=='PAUSED':
                    j=self._recover_original(db,j,keys=matching)
                hits.append(j)
                for key in matching:requested.pop(key)
            if requested:hits.append(self._new(db,'receipt',list(requested.values())))
            return {**hits[-1],'matched_batches':[j['id'] for j in hits]}

    def request_receipt_stop(self,id):
        with self.db(True,timeout=.2) as db:
            j=self._get(db,id)
            if j['kind']=='receipt' and j['state'] in ('QUEUED','YIELDED','RUNNING'):
                j['stop_requested']=True
                if j['state']!='RUNNING':j['state']='PAUSED'
                self._save(db,j,'STOP_REQUESTED')

    def claim(self,id):
        with self.db(True) as db:
            job=self._get(db,id);job.update(state='RUNNING',execution_token=uuid.uuid4().hex)
            return self._save(db,job,'CLAIMED_EXECUTION')

    def forget_missing(self,id,item_id,oid,execution_token,path):
        """Legacy orphan repair by stable identity; never touches a live source."""
        from deletion_barrier import active,SourceDeleted
        from aoxiang_workflow_state import reconcile
        with self.db(True) as db:
            job=self._get(db,id)
            if job.get('execution_token')!=execution_token:raise SourceDeleted('原执行已失效')
            found=[i for i in job['items'] if i['item_id']==item_id and (i.get('head') or i.get('basis') or {}).get('oid')==oid]
            if not found:return True
            warehouse=(found[0].get('head') or found[0].get('basis') or {}).get('warehouse')
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as source:
                if active(source,oid,warehouse):return False
            job['items']=[i for i in job['items'] if i not in found]
            for i in found:
                if i.get('purchase_id'):db.execute('DELETE FROM ax_schedules WHERE id=?',(i['purchase_id'],))
            db.execute('DELETE FROM ax_workflow_events WHERE id=? AND json_extract(payload,\'$.item_id\')=?',(id,item_id))
            if not job['items']:
                db.execute('DELETE FROM ax_workflow_events WHERE id=?',(id,));db.execute('DELETE FROM ax_workflows WHERE id=?',(id,));return True
            for n,i in enumerate(job['items']):i['position']=n
            if 'dispatch_keys' in job:job['dispatch_keys']=[k for k in job['dispatch_keys'] if k in {i['key'] for i in job['items']}]
            self._save(db,reconcile(job),'REMOVED_MISSING_SOURCE');return True

    def update(self, id, *, state=None, message=None, position=None, item_id=None, oid=None, execution_token=None, changes=None, **job_changes):
        if set(changes or {}) & {'item_id','key','head','basis','position'}:
            raise ValueError('不能修改任务项的稳定身份或来源依据')
        if set(job_changes) & {'id','items','execution_token'}:
            raise ValueError('不能通过回写替换批次身份或执行令牌')
        with self.db(True) as db:
            job = self._get(db, id)
            from deletion_barrier import SourceDeleted
            if execution_token is not None and job.get('execution_token')!=execution_token:raise SourceDeleted('原执行令牌已失效；忽略旧任务回写')
            if item_id is not None:
                matches=[i for i in job['items'] if i['item_id']==item_id]
                if len(matches)!=1:raise SourceDeleted('来源任务项已删除；不按位置写入其他订单')
                item=matches[0];head=item.get('head') or item.get('basis') or {}
                if head.get('oid')!=oid:raise SourceDeleted('来源订单身份不符')
                if self.business_path:
                    from aoxiang_order_guard import deleted_orders
                    if deleted_orders(self.business_path,[item]):raise SourceDeleted('来源订单已删除；忽略晚到回写')
                item.update(copy.deepcopy(changes or {}))
            if state:
                job['state'] = state
            if message is not None:
                job['message'] = message
            if position is not None and item_id is None:
                job['items'][position].update(copy.deepcopy(changes or {}))
            job.update(copy.deepcopy(job_changes))
            saved=self._save(db, job, 'UPDATED',item_id=item_id)
        # The transaction context has committed. Never show an optimistic PO
        # binding or a formal receipt while its transaction might roll back.
        from work_progress import committed_job
        committed_job(saved)
        return saved

    def defer_local_preview(self, id, token, *, reason='资料库忙'):
        """Resume only unreserved daily work. A prior upload is never replayed."""
        with self.db(True) as db:
            job = self._get(db,id)
            if (not token or token != job.get('execution_token') or job['kind'] != 'prepare'
                    or job['state'] != 'RUNNING' or not job.get('daily_preview')):
                return None
            attempts = job.get('local_waits',0)
            if attempts >= 2:
                return None
            for item in job['items']:
                if item['state'] in DONE_ITEM:
                    continue
                if (item['state'] not in ('PENDING','RUNNING') or item.get('package')
                        or item.get('purchase_id') or item.get('submission_started')):
                    return None
                item.update(state='PENDING',error=None)
            job.update(state='QUEUED',local_waits=attempts+1,next_poll_at=self.clock()+1+attempts,
                       message=f'实际付款已保存，{reason}，原批采购预览将在 {1+attempts} 秒后自动继续')
            return self._save(db,job,'WAIT_LOCAL_PREVIEW')

    def resume(self, id):
        with self.db(True) as db:
            job = self._get(db, id)
            if job['state'] not in ('PAUSED', 'YIELDED', 'FAILED'):
                raise ValueError('此批次不需要继续')
            scope=job.get('dispatch_keys')
            if not job.get('verification_queue') and scope is not None and not any(i['key'] in scope and i['state'] not in DONE_ITEM for i in job['items']):
                raise ValueError('上次勾选范围已经完成；请勾选其他未处理订单，再点“仅执行勾选项”')
            job['state'] = 'QUEUED'
            if job['kind']=='receipt':job['stop_requested']=False
            return self._save(db, job, 'RESUMED_ORIGINAL')

    def _recover_original(self, db, job, *, include_cancelled=False, keys=None):
        from aoxiang_workflow_state import recoverable, original_pending
        if job.get('successor'):
            return self._get(db,job['successor'])
        if job['state'] in ('QUEUED','YIELDED','RUNNING'):
            return job
        if not recoverable(job):
            return job
        selected=set(keys) if keys is not None else None
        if selected is not None and (not selected or not selected<={i['key'] for i in job['items']}):raise ValueError('所选原任务范围已变化，请刷新')
        # A stopped verification pass may hold only the tail of the old queue.
        # On explicit recovery also recheck earlier failed rows in the requested
        # scope. Never turn this pass into a submission, even for mixed batches.
        if (job['kind']=='upload' and job['state']=='PAUSED'
                and job.get('verification_only') and job.get('verification_queue')):
            queued=set(job['verification_queue'])
            scope=[]
            for item in job['items']:
                if selected is not None and item['key'] not in selected:continue
                if item.get('source_deleted') or item.get('rebuild_to'):continue
                observed=item.get('purchase_observation') or {}
                if item['item_id'] in queued or (item['state'] in ('FAILED','REVIEW','ACCEPTED')
                        and _purchase_id(item) and observed.get('taskId') and not observed.get('additionalTaskIds')):
                    scope.append(item['item_id'])
            if not scope:raise ValueError('所选范围没有可继续核对的原采购任务，原记录保留')
            job.pop('verification_resume_at',None)
            job.update(state='QUEUED',verification_queue=scope,next_poll_at=0,
                       message='仅核对原采购任务，核实明细后自动关联，不重复上传')
            return self._save(db,job,'ORIGINAL_VERIFICATION_QUEUED')
        dispatch=[]
        for item in job['items']:
            if selected is not None and item['key'] not in selected:continue
            if item.get('source_deleted') or item.get('rebuild_to'):continue
            cancelled=item['state']=='SKIPPED' and item.get('cancelled_unstarted')
            if cancelled and not include_cancelled:continue
            if item['state'] in ('PENDING','RUNNING','FAILED','REVIEW','ACCEPTED') or cancelled:
                item['previous_error']=item.get('error')
                if job['kind']=='receipt':
                    item.pop('receipt_retry',None)
                    job['stop_requested']=False
                item['error']=None
                item['state']='ACCEPTED' if job['kind']=='upload' and (item.get('purchase_observation') or {}).get('taskId') and original_pending(item) else 'PENDING'
                if cancelled:item.pop('cancelled_unstarted',None)
                dispatch.append(item['key'])
        if not dispatch:return job
        job.update(state='QUEUED',dispatch_keys=dispatch,next_poll_at=0,
                   message='已恢复原任务；先核对原采购状态，成功项及未选项保留，不重建平台采购单')
        return self._save(db,job,'RECOVERED_ORIGINAL_EXECUTION')

    def recover_original(self,id,expected_sequence,keys=None):
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence:raise ValueError('原任务已变化，请刷新后恢复')
            return self._recover_original(db,job,include_cancelled=True,keys=keys)

    def execute_selected(self,id,keys,expected_sequence):
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence:raise ValueError('批次已变化，请刷新后重新勾选')
            if job['state'] in ('RUNNING','CANCELLED'):raise ValueError('请先停止正在执行的批次；已结束批次不能直接重启')
            selected=[i for i in job['items'] if i['key'] in keys]
            if not keys or len(keys)!=len(set(keys)) or len(selected)!=len(keys):raise ValueError('请选择明确的未处理、失败或待核订单')
            if any(i['state'] not in ('PENDING','FAILED','REVIEW') for i in selected):raise ValueError('仅执行勾选的未处理、失败或待核项；就绪预览请另行确认上传')
            if self.business_path and job['kind']=='prepare':
                from aoxiang_order_guard import require_orders
                require_orders(self.business_path,selected)
            for item in selected:
                item['previous_error']=item.get('error');item['error']=None;item['state']='PENDING'
            job['dispatch_keys']=[i['key'] for i in selected];job['state']='QUEUED'
            job['message']=f'仅执行勾选的{len(selected)}项；未勾选项保留，不自动执行'
            return self._save(db,job,'EXECUTE_SELECTED_ONLY')

    def reconcile_deleted(self,path=None):
        """Drop stale local-only items; retain every durable external identity."""
        from aoxiang_order_guard import deleted_orders
        from aoxiang_workflow_state import local_preparation,reconcile
        path=path or self.business_path
        if path is None:return
        candidates=[]
        # Idle polling must not request a writer lock. Only changed local queues
        # enter the write transaction, with a fresh recheck of both repositories.
        with self.db(timeout=0) as db:
            for row in db.execute("SELECT payload FROM ax_workflows WHERE state!='RUNNING' AND (rowid IN (SELECT rowid FROM ax_workflows ORDER BY rowid DESC LIMIT 100) OR state IN ('QUEUED','YIELDED','PAUSED')) ORDER BY rowid"):
                job=json.loads(row[0])
                if job['kind']=='receipt':continue
                missing=deleted_orders(path,job['items'])
                if any(i['key'] in missing and (local_preparation(i,job['kind']) or not i.get('source_deleted')) for i in job['items']):
                    candidates.append(job['id'])
        if not candidates:return
        with self.db(True,timeout=0) as db:
            for id in candidates:
                row=db.execute('SELECT payload FROM ax_workflows WHERE id=?',(id,)).fetchone()
                if not row:continue
                job=json.loads(row[0])
                if job['state']=='RUNNING':continue
                missing=deleted_orders(path,job['items'])
                gone={i['key'] for i in job['items'] if i['key'] in missing and local_preparation(i,job['kind'])}
                changed=False
                for item in job['items']:
                    if item['key'] in missing and item['key'] not in gone and not item.get('source_deleted'):
                        item['source_deleted']=True;changed=True
                if not gone and not changed:continue
                job['items']=[i for i in job['items'] if i['key'] not in gone]
                if not job['items']:
                    db.execute('DELETE FROM ax_workflow_events WHERE id=?',(job['id'],));db.execute('DELETE FROM ax_workflows WHERE id=?',(job['id'],));continue
                for n,item in enumerate(job['items']):item['position']=n
                if 'dispatch_keys' in job:job['dispatch_keys']=[k for k in job['dispatch_keys'] if k not in gone]
                if not any(i['state']=='PENDING' for i in job['items']) and job['state'] in ACTIVE:job['state']='COMPLETED'
                job=reconcile(job);self._save(db,job,'RECONCILED_DELETED_LOCAL_ORDERS')

    def delete_local_items(self,id,keys,expected_sequence):
        from aoxiang_workflow_state import local_preparation,reconcile
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence or job['state']=='RUNNING':raise ValueError('批次变化或正在执行，请停止后重新勾选')
            selected=[i for i in job['items'] if i['key'] in keys]
            if not keys or len(keys)!=len(set(keys)) or len(selected)!=len(keys):raise ValueError('请选择要删除的本地任务项')
            if any(not local_preparation(i,job['kind']) or i['state']=='RUNNING' for i in selected):raise ValueError('所选含平台采购身份，不能按本地未执行任务删除；请核对原采购任务')
            job['items']=[i for i in job['items'] if i['key'] not in keys]
            if not job['items']:
                db.execute('DELETE FROM ax_workflow_events WHERE id=?',(id,));db.execute('DELETE FROM ax_workflows WHERE id=?',(id,));return None
            for n,item in enumerate(job['items']):item['position']=n
            if 'dispatch_keys' in job:job['dispatch_keys']=[k for k in job['dispatch_keys'] if k not in keys]
            if not any(i['state']=='PENDING' for i in job['items']) and job['state'] in ACTIVE:job['state']='COMPLETED'
            return self._save(db,reconcile(job),'DELETED_SELECTED_LOCAL_ITEMS')

    def cancel_queued(self, id):
        with self.db(True) as db:
            job = self._get(db, id)
            if job['state'] not in ('QUEUED', 'PAUSED', 'YIELDED', 'FAILED'):
                raise ValueError('先停止正在执行的批次，再取消剩余任务')
            from aoxiang_workflow_state import original_pending
            for item in job['items']:
                if item['state']=='PENDING' and not original_pending(item):
                    item.update(state='SKIPPED',cancelled_unstarted=True)
            pending=[i['key'] for i in job['items'] if i['state'] in ('PENDING','RUNNING','ACCEPTED','REVIEW','FAILED')]
            job.update(state='PAUSED' if pending else 'CANCELLED',dispatch_keys=pending,next_poll_at=0,
                       message='未开始项已取消；已受理或结果待核项保留，请恢复原任务继续核对' if pending else '未开始项已取消；可恢复原任务，采购身份保留')
            return self._save(db, job, 'CANCELLED_REMAINDER_ONLY')

    def end_local_items(self, id, keys, expected_sequence):
        """Explicitly abandon selected, never-uploaded preparation only."""
        from aoxiang_workflow_state import can_end_local, reconcile
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence:raise ValueError('批次已变化，请刷新后重新核对')
            selected=[i for i in job['items'] if i['key'] in keys]
            if not keys or len(selected)!=len(set(keys)) or len(keys)!=len(set(keys)):
                raise ValueError('所选本地任务范围已变化')
            if not all(can_end_local(job,i) for i in selected):
                raise ValueError('仅可结束未运行、未生成采购身份的本地准备；平台结果待核任务须核对原任务')
            for i in selected:
                i['state']='SKIPPED';i['ended_locally']=True
            if not any(i['state']=='PENDING' for i in job['items']) and job['state'] in ACTIVE:
                job['state']='COMPLETED'
            job=reconcile(job)
            return self._save(db,job,'ENDED_SELECTED_LOCAL_PREPARATION')

    def recover(self, *, timeout=10):
        # An empty recovery still needs an exclusive lock at COMMIT in SQLite's
        # rollback-journal mode. Don't race a read of the just-saved preview.
        # Only the scheduler owner runs recovery. Recheck all candidates under
        # the writer lock before changing a task, as for enqueue_due().
        if self.path.is_file() and self.path.stat().st_size:
            with self.db(timeout=timeout) as db:
                if not db.execute("SELECT 1 FROM ax_workflows WHERE state='RUNNING' LIMIT 1").fetchone():
                    return
        with self.db(True,timeout=timeout) as db:
            for row in db.execute("SELECT payload FROM ax_workflows WHERE state='RUNNING'").fetchall():
                job = json.loads(row[0])
                job.update(state='YIELDED' if job.get('automatic') else 'PAUSED', message='上次中断；保留确切采购及下载任务，继续前读取原状态')
                if job['kind']=='receipt':
                    if job.get('stop_requested'):
                        job['state']='PAUSED'
                    else:
                        for i in job['items']:
                            if i['state']=='RUNNING':i['state']='PENDING'
                        job.update(state='YIELDED',message='收货同步中断，自动续查原采购及已受理任务')
                if (job.get('daily_preview') and job['kind']=='prepare' and not job.get('stop_requested')
                        and all(i.get('expected_payment') and not i.get('submission_started') for i in job['items'])):
                    for i in job['items']:
                        if i['state']=='RUNNING':
                            i['state']='PENDING'
                    job.update(state='QUEUED',message='实际付款已保存，重启后核验原付款版本并继续未完成预览')
                if job.get('verification_queue'):
                    job.update(state='QUEUED', verification_only=True, next_poll_at=0)
                self._save(db, job, 'RECOVERED_WITHOUT_REPLAY')

    def queue_verification(self, id, item_ids):
        """Accept original-order lookups by stable item identity, including while busy."""
        with self.db(True) as db:
            job = self._get(db, id)
            items = {i['item_id']: i for i in job['items']}
            if job['kind'] != 'upload' or job['state'] == 'CANCELLED' or job.get('successor'):
                raise ValueError('请打开可核对的原采购批次')
            if not item_ids or any(k not in items or items[k].get('source_deleted') or items[k].get('rebuild_to')
                                   or not _purchase_id(items[k]) or items[k]['state'] not in ('ACCEPTED','FAILED','REVIEW','BOUND')
                                   for k in item_ids):
                raise ValueError('原仓单或采购任务已变化，请刷新后核对')
            queue = list(dict.fromkeys([*job.get('verification_queue', []), *item_ids]))
            job['verification_queue'] = queue
            if job['state'] not in ('RUNNING', 'QUEUED', 'YIELDED') or job.get('verification_only'):
                if job['state'] != 'RUNNING':
                    job.update(state='QUEUED', verification_only=True, next_poll_at=0)
            job['message'] = f'已排入原单核对 {len(queue)} 单'
            return self._save(db, job, 'ORIGINAL_VERIFICATION_QUEUED')

    def settle_verification(self, id, item_id, execution_token, changes, *, retry=None):
        with self.db(True) as db:
            job = self._get(db, id)
            if job.get('execution_token') != execution_token:
                from deletion_barrier import SourceDeleted
                raise SourceDeleted('原核对任务已变化')
            for item in job['items']:
                if item['item_id'] == item_id:
                    item.update(changes)
                    if retry:
                        item['verification_retry'] = retry
                    else:
                        item.pop('verification_retry', None)
                    break
            else:
                retry = None
            if not retry:
                job['verification_queue'] = [k for k in job.get('verification_queue', []) if k != item_id]
            return self._save(db, job, 'ORIGINAL_VERIFICATION_RESULT', item_id=item_id)

    def record_purchase_wait(self, id, item_id, execution_token, error, retry):
        """Save local retry metadata even while the source database is busy."""
        from deletion_barrier import SourceDeleted
        with self.db(True) as db:
            job = self._get(db, id)
            if job['kind'] != 'upload' or job.get('execution_token') != execution_token:
                raise SourceDeleted('原采购执行已变化')
            item = next((i for i in job['items'] if i['item_id'] == item_id), None)
            if item is None or item['state'] not in ('PENDING', 'ACCEPTED'):
                raise SourceDeleted('原采购任务已变化；不添加自动核对')
            item.update(error=error, purchase_retry=retry)
            if retry is None:
                item['state'] = 'REVIEW'
            event = 'PURCHASE_RETRY_SCHEDULED' if retry else 'PURCHASE_REVIEW_REQUIRED'
            return self._save(db, job, event, item_id=item_id)

    def finish_upload(self, id, execution_token, state, *, next_poll_at=0, message=None, verification=False):
        from aoxiang_workflow_state import reconcile, summary
        with self.db(True) as db:
            job = self._get(db, id)
            if job.get('execution_token') != execution_token:
                from deletion_barrier import SourceDeleted
                raise SourceDeleted('原采购执行已变化')
            if job.get('verification_queue'):
                if not verification and state == 'QUEUED':
                    job['verification_resume_at'] = next_poll_at
                queued = set(job['verification_queue'])
                due = min(((i.get('verification_retry') or {}).get('at', 0)
                           for i in job['items'] if i['item_id'] in queued), default=0)
                job.update(state='QUEUED', verification_only=True, next_poll_at=due,
                           message=f'原单核对 {len(queued)} 单' + (' · 等待自动重试' if due > self.clock() else ' · 已排队'))
            elif verification:
                job.pop('verification_only', None)
                resume_at = job.pop('verification_resume_at', None)
                job.update(state='COMPLETED', next_poll_at=0)
                job = reconcile(job)
                if resume_at is not None:
                    job.update(state='QUEUED', next_poll_at=resume_at, message=summary(job))
            else:
                job.update(state=state, next_poll_at=next_poll_at, message=message or summary({**job, 'state': state}))
            return self._save(db, job, 'UPLOAD_PASS_FINISHED')

    def retry_items(self, id, positions, expected_sequence):
        """Re-arm original items; keep package IDs and successful siblings intact."""
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence:raise ValueError('批次状态已变化，请刷新后重试')
            if not positions or len(set(positions))!=len(positions):raise ValueError('请选择失败或待核任务')
            if job['state']=='CANCELLED':raise ValueError('本批已结束，请使用后续新批次')
            for n in positions:
                if n<0 or n>=len(job['items']) or job['items'][n]['state'] not in ('FAILED','REVIEW'):raise ValueError('仅可重跑失败或核对待核项')
            for n in positions:
                item=job['items'][n];item['attempts']=item.get('attempts',0)+1
                if job['kind']=='receipt':
                    item.pop('receipt_retry',None)
                    job.update(stop_requested=False,next_poll_at=0)
                item['previous_error']=item.get('error');item['state']='PENDING';item['error']=None
            if job['state']!='RUNNING':job['state']='QUEUED'
            if job['state']=='QUEUED':job['dispatch_keys']=[job['items'][n]['key'] for n in positions]
            job['message']='原任务已排入重跑；成功项保持，采购仍核对原任务号'
            return self._save(db,job,'RETRY_ORIGINAL_ITEMS')

    def finish_and_new(self,id,expected_sequence):
        """New execution batch, same immutable external task identities."""
        with self.db(True) as db:
            job=self._get(db,id)
            if job['sequence']!=expected_sequence:raise ValueError('批次已变化，请重新核对')
            if job['state']=='RUNNING':raise ValueError('请先停止，等待当前安全阶段退出')
            if job.get('successor'):return self._get(db,job['successor'])
            if any(i['state']=='ACCEPTED' for i in job['items']):
                raise ValueError('已有平台受理项，请使用“恢复并继续原任务”核对；不能封住原受理结果')
            items=[{**i,'state':'PENDING'} for i in job['items'] if i['state'] in ('PENDING','FAILED') or i.get('cancelled_unstarted')]
            for item in items:item.pop('cancelled_unstarted',None)
            if any(i['state'] in ('RUNNING','REVIEW') for i in job['items']):raise ValueError('仍有正在执行或结果待核项，请先核对原任务再新建')
            if not items:raise ValueError('没有未开始或失败项需要转入新批次')
            job['state']='CANCELLED';self._save(db,job,'ENDED_KEEP_SUCCESS')
            new=self._new(db,job['kind'],items,predecessor=id,**{k:job[k] for k in ('prepared_id','confirmed_sequence','template_receipt') if k in job})
            job=self._get(db,id);job['successor']=new['id'];self._save(db,job,'LINKED_SUCCESSOR')
            return new

    def schedules(self):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM ax_schedules ORDER BY rowid')]

    def _manual_receipt_projection(self, purchase_id, record):
        # No periodic watch and no user pause timestamp. A later explicit
        # pause writes updated_at and takes precedence even after enqueue.
        return dict(id=purchase_id, basis=record['basis'], order_id=record['scope']['orderId'],
                    terminal=False, final_pending=False, failures=0, active_job=None,
                    created_at=self.clock(), enabled=False, automation_paused=True, interval_seconds=1800)

    def recover_receipt_backlog(self, *, timeout=10):
        """Revisit only failed original reads. Never enable/clear a schedule here."""
        if not self.business_path:return []
        from aoxiang_receipt_scope import assess, historic_read_failures, restorable_payment_receipts
        from receipt_continuity import configuration_change, PLATFORM
        def eligible(s):
            err=s.get('last_error') or {}
            return (not s.get('retired') and not s.get('payment_review')
                    and not (s.get('automation_paused') and s.get('updated_at'))
                    and not s.get('read_recovery_exhausted') and
                    (err.get('code') in PLATFORM|{'IDENTITY_RESPONSE_TIMEOUT','PROCESS_INTERRUPTED'}
                     or configuration_change(err)))
        with self.db(timeout=timeout) as db:
            known={row[0]:json.loads(row[1]) for row in db.execute('SELECT id,payload FROM ax_schedules ORDER BY rowid')}
        candidates=[v for v in known.values() if eligible(v)]
        candidates.extend(v for v in historic_read_failures(self.folder) if v['id'] not in known and eligible(v))
        if not candidates:return []
        linked=restorable_payment_receipts(self.folder,candidates,check_retired=False)
        proposed=[dict(key=s['id'],purchase_id=s['id'],basis=s['basis'],order_id=s['order_id'],
                       display_name=s.get('display_name'),receipt_since=linked[s['id']].get('sequence'))
                  for s in candidates if s['id'] in linked]
        if not proposed:return []
        states=assess(self.business_path,proposed)
        with self.db(True,timeout=timeout) as db:
            hold=set()
            for row in db.execute("SELECT payload FROM ax_workflows WHERE state IN (?,?,?,?)",ACTIVE):
                j=json.loads(row[0])
                if j['kind']=='receipt':hold.update(i['key'] for i in j['items'])
            items=[]
            for item in proposed:
                key=item['key']
                if key in hold or not states[key]['eligible'] or states[key].get('payment_review'):continue
                row=db.execute('SELECT payload FROM ax_schedules WHERE id=?',(key,)).fetchone()
                if (json.loads(row[0]) if row else None)!=known.get(key):continue
                if not row:
                    # Old manual queries could leave only the native ledger.
                    # Commit its verified projection with the one-off job so the
                    # dispatch guard can still reject removal or a later pause.
                    record=linked[key]
                    if not eligible({'last_error':record.get('error')}):
                        continue
                    monitor=self._manual_receipt_projection(key,record)
                    monitor.update(last_error=record['error'],last_state=record['state'],needs_review=True,
                                   summary=record.get('summary'),terminal=bool(record.get('terminal')),
                                   local_head=states[key]['head'],next_at=self.clock()+monitor['interval_seconds'])
                    db.execute('INSERT INTO ax_schedules VALUES(?,?)',(key,encoded(monitor)))
                items.append(item)
            return [self._new(db,'receipt',items[k:k+MAX_ORDERS],backlog_recovery=True,
                              message='正在核对历史采购，仅续查原单和已受理的导出任务')
                    for k in range(0,len(items),MAX_ORDERS)]

    def schedule(self, purchase_id):
        with self.db() as db:
            row = db.execute('SELECT payload FROM ax_schedules WHERE id=?', (purchase_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def configure_schedules(self, records, minutes, enabled):
        if type(minutes) is not int or not 5 <= minutes <= 1440:
            raise ValueError('同步周期须为5至1440分钟；未启用前不会自动查询')
        with self.db(True) as db:
            if enabled and self.business_path:
                from aoxiang_receipt_scope import require
                require(self.business_path,[{'key':r['id'],'basis':r['basis']} for r in records])
            for r in records:
                old = db.execute('SELECT payload FROM ax_schedules WHERE id=?', (r['id'],)).fetchone()
                s = json.loads(old[0]) if old else {'id': r['id'], 'basis': r['basis'], 'order_id': r['binding']['orderId'], 'terminal': False, 'final_pending': False, 'failures': 0, 'active_job': None, 'created_at': self.clock()}
                if enabled and (s['terminal'] or r.get('receipt_terminal') or r.get('platform_status')=='已作废' or r['binding'].get('status')=='已作废'):
                    raise ValueError('已完成或已作废订单不能重新启用常规监控；已完成的实收待办仍保留')
                if enabled and self.business_path and s.get('retired'):
                    if s['basis']!=r['basis'] or s['order_id']!=r['binding']['orderId']:
                        raise ValueError('原监听与所选采购关联已变化，不能换绑恢复')
                    event_id='schedule:'+r['id']
                    seq=db.execute('SELECT coalesce(max(sequence),0)+1 FROM ax_workflow_events WHERE id=?',(event_id,)).fetchone()[0]
                    db.execute('INSERT INTO ax_workflow_events VALUES(?,?,?)',(event_id,seq,encoded({'at':self.clock(),'event':'RECEIPT_MONITOR_REVALIDATED','order_id':s['order_id'],
                        'before':{k:s.get(k) for k in ('retired','retired_reason','enabled','automation_paused')}})))
                    s.update(retired=False,retired_reason=None)
                s.update(enabled=bool(enabled), automation_paused=not enabled, display_name=r.get('target', {}).get('displayName'), interval_seconds=minutes * 60, next_at=self.clock(), updated_at=self.clock())
                db.execute('INSERT INTO ax_schedules VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload', (r['id'], encoded(s)))

    def _due(self, db):
        due=[]
        for row in db.execute("SELECT payload FROM ax_schedules WHERE json_extract(payload,'$.enabled')=1 OR json_extract(payload,'$.final_pending')=1 ORDER BY rowid").fetchall():
            s=json.loads(row[0])
            if s.get('active_job'):
                job=self._get(db,s['active_job'])
                if job['state'] in ('PAUSED','FAILED') or job['state'] in ACTIVE:continue
                s['active_job']=None
            if s.get('retired') or (s.get('summary') or {}).get('status')=='已作废':continue
            read_only = (s.get('payment_review') and not s['terminal']
                         and (s.get('last_error') or {}).get('code') in (None,'RECEIPT_PAYMENT_REVIEW'))
            if (not s.get('automation_paused') and (s.get('enabled') and not s['terminal'] or s.get('final_pending'))
                    and s.get('next_at',0)<=self.clock() and (not s.get('needs_review') or read_only)):
                due.append(s)
        if self.business_path and due:
            from aoxiang_receipt_scope import assess
            states=assess(self.business_path,[{'key':s['id'],'basis':s['basis']} for s in due])
            due=[s for s in due if states[s['id']]['eligible']]
        return due

    def enqueue_due(self, *, timeout=10):
        # Idle polling takes no write lock. Recheck everything inside the write
        # transaction, so a concurrent pause/change never uses a stale read plan.
        with self.db(timeout=timeout) as db:
            if not self._due(db):return None
        with self.db(True,timeout=timeout) as db:
            due=self._due(db)
            if not due:
                return None
            # Existing manual batches take precedence; do not duplicate their selected orders.
            busy = set()
            for row in db.execute('SELECT payload FROM ax_workflows WHERE state IN (?,?,?,?)', ACTIVE):
                job = json.loads(row[0])
                if job['kind'] == 'receipt': busy.update(i['key'] for i in job['items'])
            items = [{'key': s['id'], 'purchase_id': s['id'], 'basis': s['basis'], 'display_name': s.get('display_name'), 'order_id': s['order_id']} for s in due if s['id'] not in busy][:256]
            if not items:
                return None
            job = self._new(db, 'receipt', items, automatic=True)
            for s in due:
                if s['id'] in {i['key'] for i in items}:
                    s['active_job'] = job['id']
                    db.execute('UPDATE ax_schedules SET payload=? WHERE id=?', (encoded(s), s['id']))
            return job

    def observe_schedule(self, purchase_id, record, *, error=None, review=False, acknowledgement_verified=False,
                         exhausted=False):
        local_head=None
        local=None
        if record and self.business_path and record.get('basis'):
            from aoxiang_receipt_scope import assess
            local=assess(self.business_path,[{'key':purchase_id,'basis':record['basis']}])[purchase_id]
            if local['eligible']:local_head=local['head']
        with self.db(True) as db:
            row = db.execute('SELECT payload FROM ax_schedules WHERE id=?', (purchase_id,)).fetchone()
            if not row:
                if not local_head or not (record.get('scope') or {}).get('orderId'):return
                s=self._manual_receipt_projection(purchase_id,record)
            else:s = json.loads(row[0])
            if record and ((record.get('basis') and record['basis'] != s['basis'])
                           or ((record.get('scope') or {}).get('orderId') not in (None,s['order_id']))):
                raise ValueError('原采购或收货任务关联已变化，请核对原单')
            if self.business_path:
                from aoxiang_order_guard import deleted_orders
                if deleted_orders(self.business_path,[{'key':purchase_id,'basis':s['basis']}]):return
            terminal = s['terminal'] or bool((record or {}).get('terminal'))
            if record:
                s['last_state'] = record['state']
                s['summary'] = record.get('summary')
                if record.get('state') in ('IDLE','SYNCED','VOIDED') and not error:
                    s.pop('read_recovery_exhausted',None)
                if local_head:s['local_head']=local_head
            if record and record['state']=='SYNCED' and record.get('hostReceipt'):
                self._finish_reviewed_receipt(db,purchase_id,s,record,acknowledgement_verified)
            payment_review=s.get('payment_review',False) if local is None else bool(local.get('payment_review'))
            if (record or {}).get('state') in ('SYNCED','VOIDED','VOIDED_REVIEW'):
                payment_review=False
            if exhausted:s['read_recovery_exhausted']=True
            if record and record['state']=='RUNNING' and not error:
                # Started is not proof of recovery. Preserve the last error until a fresh result.
                error=s.get('last_error')
                review=s.get('needs_review',False)
            s.update(terminal=terminal, enabled=s['enabled'] and not terminal, needs_review=bool(review or payment_review), last_error=error,
                     last_observed_at=self.clock(), failures=s['failures'] + 1 if error else 0)
            if payment_review or 'payment_review' in s:s['payment_review']=payment_review
            voided=(record or {}).get('terminalKind')=='VOIDED' or (s.get('summary') or {}).get('status')=='已作废'
            if voided:
                s['enabled']=False;s['automation_paused']=True
                s['needs_review']=s['needs_review'] or s.get('last_state')=='VOIDED_REVIEW'
            s['final_pending'] = terminal and not voided and s.get('last_state') != 'SYNCED'
            s['next_at'] = self.clock() + min(86400, s['interval_seconds'] * (2 ** min(s['failures'], 6)))
            db.execute('INSERT INTO ax_schedules VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload', (purchase_id,encoded(s)))

    def _finish_reviewed_receipt(self, db, purchase_id, schedule, record, verified):
        """Reconcile the original waiting item after the component confirms the host receipt."""
        receipt = record['hostReceipt']
        if (not (schedule.get('payment_review') or verified) or receipt.get('number')!=schedule['basis'].get('number')
                or receipt.get('stage')!='receipt'):
            return
        from aoxiang_workflow_state import reconcile
        rows = db.execute("""SELECT payload FROM ax_workflows
            WHERE state NOT IN ('RUNNING','CANCELLED') AND json_extract(payload,'$.kind')='receipt'
              AND EXISTS (SELECT 1 FROM json_each(payload,'$.items')
                WHERE json_extract(value,'$.purchase_id')=?)""",(purchase_id,)).fetchall()
        for raw, in rows:
            job = json.loads(raw)
            changed = False
            for item in job['items']:
                if (item.get('purchase_id')==purchase_id and item['basis']==schedule['basis']
                        and item['order_id']==schedule['order_id']
                        and (item['state']=='PENDING' or (item.get('error') or {}).get('code')=='RECEIPT_PAYMENT_REVIEW'
                             or verified and item['state'] in ('REVIEW','FAILED'))):
                    item.update(state='SYNCED',error=None,result={'receipt':receipt,'summary':record.get('summary')})
                    changed = True
            if changed:
                if all(item['state'] in DONE_ITEM for item in job['items']):
                    job['state']='COMPLETED'
                self._save(db,reconcile(job),'REVIEWED_RECEIPT_SYNCED')

    def retire_receipt_sources(self):
        """Retire local scheduling projections, retaining all external identities."""
        if not self.business_path:return
        from aoxiang_receipt_scope import PAYMENT_CHANGED, PAYMENT_REVIEW, assess, restorable_payment_receipts
        with self.db(timeout=0) as db:
            schedules=[json.loads(r[0]) for r in db.execute('SELECT payload FROM ax_schedules')]
            jobs=[json.loads(r[0]) for r in db.execute("SELECT payload FROM ax_workflows WHERE state IN ('QUEUED','YIELDED','PAUSED','FAILED')")]
        items=[{'key':s['id'],'basis':s['basis']} for s in schedules
               if not s.get('retired') or s.get('retired_reason')==PAYMENT_CHANGED]
        items += [i for j in jobs if j['kind']=='receipt' for i in j['items'] if i['state'] not in DONE_ITEM]
        if not items:return
        states=assess(self.business_path,items)
        invalid={k:v['reason'] for k,v in states.items() if not v['eligible'] and not v.get('retain_receipt')}
        voided={s['id'] for s in schedules if (s.get('summary') or {}).get('status')=='已作废' and (s.get('enabled') or s.get('final_pending'))}
        projection={s['id'] for s in schedules if s['id'] in states and states[s['id']]['eligible'] and s.get('summary') and not s.get('local_head')}
        review={s['id'] for s in schedules if states.get(s['id'],{}).get('payment_review')
                and not s.get('retired') and s.get('last_state') not in ('SYNCED','VOIDED','VOIDED_REVIEW')
                and not s.get('payment_review')}
        recoverable = restorable_payment_receipts(self.folder, [
            s for s in schedules if (states.get(s['id'],{}).get('payment_review') or {}).get('added_zero_skus')])
        active_invalid={s['id'] for s in schedules if s['id'] in invalid and not s.get('retired')}
        if not active_invalid and not voided and not projection and not review and not recoverable and not any(
                i['key'] in invalid and i['state'] not in DONE_ITEM for j in jobs if j['kind']=='receipt' for i in j['items']):
            return
        with self.db(True,timeout=0) as db:
            # Recheck after taking the projection lock; no business transaction is changed.
            fresh=assess(self.business_path,items)
            invalid={k:v['reason'] for k,v in fresh.items() if not v['eligible'] and not v.get('retain_receipt')}
            restored = {}
            for s in schedules:
                if not any(s['id'] in group for group in (active_invalid, voided, projection, review, recoverable)):
                    continue
                row=db.execute('SELECT payload FROM ax_schedules WHERE id=?',(s['id'],)).fetchone()
                if not row:continue
                current=json.loads(row[0]);current['updated_at']=self.clock()
                change = fresh.get(s['id'],{}).get('payment_review')
                if s['id'] in invalid or s['id'] in voided:current.update(enabled=False,automation_paused=True,final_pending=False,
                    retired=s['id'] in invalid,retired_reason=invalid.get(s['id'],'平台已观察到作废，停止常规同步；原事实保留'))
                elif change and change['added_zero_skus'] and s['id'] in recoverable:
                    observation = restorable_payment_receipts(self.folder,[current]).get(s['id'])
                    if not observation:
                        continue
                    # rc14 overwrote both automation flags when retiring a source.
                    # Recover the manual task and preserve the saved pause and interval.
                    terminal = bool(observation['terminal'])
                    current.update(retired=False,retired_reason=None,terminal=terminal,final_pending=terminal,
                                   summary=observation.get('summary'),last_state=observation['state'],
                                   payment_review=True,needs_review=True,
                                   last_error={'code':'RECEIPT_PAYMENT_REVIEW','message':PAYMENT_REVIEW})
                    restored[s['id']] = current
                elif change and not current.get('retired') and current.get('last_state') not in ('SYNCED','VOIDED','VOIDED_REVIEW'):
                    current.update(payment_review=True,needs_review=True,retired=False,retired_reason=None,
                                   final_pending=bool(current['terminal']))
                if s['id'] in fresh and fresh[s['id']]['eligible']:current['local_head']=fresh[s['id']]['head']
                db.execute('UPDATE ax_schedules SET payload=? WHERE id=?',(encoded(current),s['id']))
            for old in jobs:
                if old['kind']!='receipt':continue
                job=self._get(db,old['id']);changed=False
                if job['state']=='RUNNING':continue
                for item in job['items']:
                    if item['key'] in invalid and item['state'] not in DONE_ITEM:
                        item.update(state='SKIPPED',source_retired=True,error={'code':'RECEIPT_SOURCE_RETIRED','message':invalid[item['key']]});changed=True
                if changed:
                    from aoxiang_workflow_state import reconcile
                    if all(i['state'] in DONE_ITEM for i in job['items']):job['state']='CANCELLED' if all(i['state']=='SKIPPED' for i in job['items']) else 'COMPLETED'
                    self._save(db,reconcile(job),'RECEIPT_SOURCE_RETIRED')
            if restored:
                self._restore_payment_receipt_items(db, restored)

    def _restore_payment_receipt_items(self, db, schedules):
        from aoxiang_receipt_scope import PAYMENT_CHANGED, PAYMENT_REVIEW
        from aoxiang_workflow_state import reconcile
        rows = db.execute("""SELECT id FROM ax_workflows
            WHERE state!='RUNNING' AND json_extract(payload,'$.kind')='receipt'
              AND EXISTS (SELECT 1 FROM json_each(payload,'$.items')
                WHERE json_extract(value,'$.purchase_id') IN (SELECT value FROM json_each(?)))""",
                          (encoded(list(schedules)),)).fetchall()
        for id, in rows:
            job = self._get(db,id)
            if job.get('successor'):
                continue
            changed = False
            for item in job['items']:
                s = schedules.get(item.get('purchase_id'))
                error = item.get('error') or {}
                if (s and item['basis']==s['basis'] and item['order_id']==s['order_id'] and item['state']=='SKIPPED'
                        and item.get('source_retired') and not item.get('ended_locally') and not item.get('cancelled_unstarted')
                        and (error.get('code'),error.get('message'))==('RECEIPT_SOURCE_RETIRED',PAYMENT_CHANGED)):
                    item.pop('source_retired')
                    item.update(state='REVIEW',error={'code':'RECEIPT_PAYMENT_REVIEW','message':PAYMENT_REVIEW})
                    changed = True
            if changed:
                if job['state']=='CANCELLED':
                    job['state']='COMPLETED_WITH_ERRORS'
                self._save(db,reconcile(job),'RECEIPT_PAYMENT_RESTORED')
