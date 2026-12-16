"""Read-only history projections; disposable cache never participates in signing/export.

All heavy functions are module-level spawn targets and have no Qt dependency.
"""
import hashlib,json,sqlite3,os,gc
from contextlib import closing
from pathlib import Path
from normal_orders import read_repository as repository
import work_repository as wr
from order_keys import expected_current_revision
from result_semantics import fmt,order_quantity,order_amount,explanation
import new_products
import history_snapshot
from runtime_support import Cancelled, checkpoint

SCHEMA=3
import archive_orders as ao
import warehouse_execution as execution

def revision_options(path, day, store, warehouse, displayed_revision, oid=None):
    """List revisions for the selected warehouse, with the old parent fallback."""
    with closing(wr.read_connection(path)) as db:
        parent = db.execute(
            "SELECT oid FROM normal_orders WHERE day=? AND store=? AND " +
            ('oid=?' if oid else "kind='normal_model'"),
            (day, store, oid) if oid else (day, store),
        ).fetchone()
        revisions = execution.heads(db, [{'oid': parent[0]}], history=True) if parent else []
    matching = [head for head in revisions if head['warehouse'] == warehouse]
    if not matching:
        return [(f'V{i:03d}', i) for i in range(1, displayed_revision + 1)]
    return [
        (f"V{head.get('child_revision', head['revision']):03d}" +
         (' · 当前' if head['revision'] == head['current_revision'] else ' · 历史'),
         head['revision'])
        for head in sorted(matching, key=lambda head: head['revision'])
    ]


def detail_head(path, day, store, warehouse, revision, oid=None):
    """Resolve a selected source revision before requesting its verified detail."""
    repo = repository(path)
    with closing(repo.work.connect()) as db:
        row = db.execute(
            'SELECT o.oid,o.number,o.current,r.digest,r.saved FROM normal_orders o '
            'JOIN normal_revisions r ON o.oid=r.oid WHERE o.day=? AND o.store=? AND r.revision=?' +
            (' AND o.oid=?' if oid else ''), (day, store, revision, oid) if oid else (day, store, revision),
        ).fetchone()
    if row is None:
        raise ValueError('归档修订不存在')
    oid, number, current, digest, saved = row
    head = {'oid': oid, 'number': number, 'current_revision': current,
            'digest': digest, 'saved': saved, 'day': day, 'store': store,
            'revision': revision, 'warehouse': warehouse}
    with closing(repo.work.connect()) as db:
        if execution.has_parent(db, oid):
            for child in execution.heads(db, [head], history=True):
                if child['warehouse'] == warehouse and child['revision'] == revision:
                    return child
            raise ValueError('该仓历史修订不存在或已删除')
    return head


def identity(path):
    p=Path(path).resolve();s=p.stat()
    return hashlib.sha256(wr.dumps([str(p),s.st_dev,s.st_ino,s.st_ctime_ns]).encode()).hexdigest()


def key(path,head):
    parts=[SCHEMA,identity(path),head['oid'],head['revision'],head['digest'],head['saved']]
    if head.get('snapshot_digest'):parts.extend([head.get('warehouse'),head['snapshot_digest'],head.get('execution_epoch')])
    return wr.dumps(parts)


def summary_record(head,result):
    from result_semantics import summarize
    children=[]
    for wh in ao.scopes(result['rows']):
        rows=[d for d in result['rows'] if ao.warehouse(d)==wh]
        children.append({'warehouse':wh,'summary':summarize(rows),'search':[_product_search(d) for d in rows]})
    return {**head,'name':result['store_name'],'summary':result['summary'],'children':children}


def _product_search(row):
    return (row['E']+' '+str(row.get('D',''))).lower()


def project(order, cancel=None):
    from history_trace import product
    from new_product_focus import members
    from result_semantics import saved_model_version
    payload = order['payload']
    result = payload['result']
    rows = result['rows']
    focus = members(payload.get('new_focus'))
    trace = []
    for row in rows:
        if len(trace) % 256 == 0:
            checkpoint(cancel)
        trace.append(product(row, focus))
    return {'trace':trace, 'model_version':saved_model_version(result, payload.get('model_version')),
        'head':{k:v for k,v in order.items() if k!='payload'},
        'summary':order['payload']['result']['summary'],
        'warehouses':[ao.warehouse(d) for d in rows],
        'rows':[[fmt(v) for v in (d['E'],d.get('D'),new_products.category(d),d.get('AS'),d.get('_candidate_qty'),order_quantity(d),order_amount(d),explanation(d))] for d in rows],
        'search':[_product_search(d) for d in rows]}


def projection_checksum(values):
    """Same UTF-8 concatenation digest, without full joined text/bytes copies."""
    checksum=hashlib.sha256()
    for value in values:
        for start in range(0,len(value),65536):
            checksum.update(value[start:start+65536].encode('utf-8'))
    return checksum.hexdigest()


class Index:
    """Atomic per-revision publication; a broken cache is discarded, never the source."""
    def __init__(self,path):self.path=Path(path)
    def connect(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        try:
            db=sqlite3.connect(self.path);db.execute('CREATE TABLE IF NOT EXISTS views(k TEXT PRIMARY KEY,summary TEXT NOT NULL,search TEXT NOT NULL,projection TEXT NOT NULL,checksum TEXT NOT NULL)');return db
        except sqlite3.DatabaseError:
            try:db.close()
            except Exception:pass
            # Retain damaged derived data for diagnosis; no source DB operation.
            import uuid
            self.path.rename(self.path.with_name(self.path.name+'.bad-'+uuid.uuid4().hex))
            return self.connect()
    def get(self,k,detail=False):
        with closing(self.connect()) as db:
            row=db.execute('SELECT summary,search,projection,checksum FROM views WHERE k=?',(k,)).fetchone()
        if row is None:return None
        if projection_checksum(row[:3])!=row[3]:return None
        try:
            stored=wr.loads(row[0]);record=stored
            projection=json.loads(row[2]) if detail else None
            if detail and projection is None:return None
            return {'record':record,'search':json.loads(row[1]),'projection':projection}
        except (ValueError,TypeError,KeyError):return None
    def put(self,k,record,view,*,search=None):
        if search is None:
            search=view['search']
        values=[wr.dumps(record),json.dumps(search,ensure_ascii=False),json.dumps(view,ensure_ascii=False)]
        with closing(self.connect()) as db,db:db.execute('INSERT OR REPLACE INTO views VALUES(?,?,?,?,?)',(k,*values,projection_checksum(values)))


def _collect_archive_rows(_profile, rows):
    return list(rows)


def cached(path,cache,head,detail=False,cancel=None):
    # A stale cache is never authority for a permanently removed order.
    with closing(wr.read_connection(path)) as check:
        managed=bool(head.get('warehouse') and execution.has_parent(check,head['oid']))
        if managed:
            source=check.execute('SELECT identity_digest,snapshot_digest FROM warehouse_execution_revisions WHERE oid=? AND warehouse=? AND source_revision=?',(head['oid'],head['warehouse'],head['revision'])).fetchone()
            if not execution.is_active(check,head['oid'],head['warehouse']) or not source or source[0]!=head['digest']:raise ValueError('仓单已删除或变化，请刷新')
            head={**head,'snapshot_digest':source[1]}
        else:
            source=check.execute('SELECT digest FROM normal_revisions WHERE oid=? AND revision=?',(head['oid'],head['revision'])).fetchone()
            if not source or source[0]!=head['digest']:raise ValueError('归档已删除或变化，请刷新')
        idx=Index(cache);k=key(path,head);hit=idx.get(k,detail)
        if hit is not None and (not detail or 'trace' in hit['projection']):return hit
        before=identity(path)
        repo=repository(path)
        if detail:
            order=execution.get_order(repo,head,view='export',db=check)
            if order is None or order['digest']!=head['digest']:raise ValueError('归档来源已变化，请刷新')
            payload=order['payload']
            result=payload['result']
            work_revision=payload.get('work_revision')
            if not managed:
                import storage_chunks
                raw=check.execute('SELECT payload FROM normal_revisions WHERE oid=? AND revision=?',(head['oid'],head['revision'])).fetchone()
                work_revision=storage_chunks.load(raw[0],check,paths=[('work_revision',)]).get(('work_revision',))
            view=project(order, cancel)
            search=view['search']
        else:
            try:
                result, work_revision, rows = history_snapshot.read(
                    check, head, _collect_archive_rows, managed=managed, work_metadata=True, cancel=cancel,
                )
            except Cancelled as exc:
                raise InterruptedError(str(exc)) from exc
            result={**result,'rows':rows}
            search=[_product_search(row) for row in rows]
            view=None
        if before!=identity(path):raise ValueError('归档来源已变化，请刷新')
        record=summary_record(head,result)
        import history_forms
        paths=[('catalogs',child['warehouse'],'source_sha256') for child in record['children']]
        metadata=history_forms.work_parts(repo,{'payload':{'work_revision':work_revision}},paths,db=check)
    for child in record['children']:child['source_sha256']=metadata.get(('catalogs',child['warehouse'],'source_sha256'))
    if cancel is not None and cancel.is_set():raise InterruptedError('已取消')
    idx.put(k,record,view,search=search)
    return {'record':record,'search':search,'projection':view}


class EvidenceCache:
    def __init__(self, fence):
        self.fence = fence
        self.key = None
        self.order = None
        self.rows = {}

    def load(self, repo, head):
        stamp = self.fence()
        key = tuple(head.get(k) for k in ('oid','warehouse','revision','digest','snapshot_digest','execution_epoch'))
        if stamp is not None and self.key == (stamp, key):
            return self.order
        self.order, self.rows, self.key = None, {}, None
        order = execution.get_order(repo, head)
        if order is None or order['digest'] != head['digest']:
            raise ValueError('归档来源已变化，请刷新')
        wh = head.get('warehouse')
        if wh:
            order = {**order, 'warehouse':wh}
        rows = (r for r in order['payload']['result']['rows'] if not wh or ao.warehouse(r)==wh)
        for row in rows:
            self.rows.setdefault(str(row['E']), row)
        self.order = order
        if stamp is not None and stamp == self.fence():
            self.key = (stamp, key)
        return order


def execute(path,cache,request,cancel,progress,*,evidence_cache=None):
    if request.get('kind')=='business_home':
        from business_flow import read_home
        return read_home(path,cache,cancel,progress)
    if request.get('kind')=='jst_results':
        import jst_results
        return jst_results.read(path,cache,request['day'],request.get('scope'),lambda p:progress({'text':str(p),'done':p.current,'total':p.total}),cancel,request.get('batch_id'),request.get('date_end'),platform_tracking=request.get('platform_tracking',False),order_kind=request.get('order_kind','normal_model'),batch_details=request.get('batch_details',False),scope_refs=request.get('scope_refs'))
    if request.get('kind')=='daily_batch':
        import daily_batch
        return daily_batch.read(path,cache,request,cancel,progress)
    if request.get('kind')=='lifecycle':
        import lifecycle_home
        return lifecycle_home.read(path,cache,request,cancel,progress)
    repo=repository(path);kind=request['kind']
    if kind=='followup':
        import followup
        return followup.read(path,cache,request,cancel,progress)
    if kind=='list':
        from datetime import date
        start,end=request.get('from',''),request.get('to','')
        for value in (start,end):
            if value and date.fromisoformat(value).isoformat()!=value:raise ValueError('日期请填写YYYY-MM-DD')
        if start and end and start>end:raise ValueError('起始日期不能晚于结束日期')
        parent_heads=repo.headers();records=[];matches=[];needle=request.get('search','').strip().lower()
        with closing(repo.work.connect()) as db:
            managed=execution.managed(db,(h['oid'] for h in parent_heads))
            child_heads=execution.heads(db,[h for h in parent_heads if h['oid'] in managed]) if managed else []
            by_parent={}
            for h in child_heads:by_parent.setdefault(h['oid'],[]).append(h)
            heads=[child for h in parent_heads for child in (by_parent.get(h['oid'],[]) if h['oid'] in managed else [h])]
            visibility=ao.states(db)
            retained={r[0] for r in db.execute('SELECT sha FROM source_files')} if db.execute("SELECT 1 FROM sqlite_master WHERE name='source_files'").fetchone() else set()
        for i,h in enumerate(heads):
            if cancel.is_set():raise InterruptedError('已取消')
            item=cached(path,cache,h,cancel=cancel)
            for child in item['record']['children']:
                wh=child['warehouse'];state=visibility.get((h['oid'],wh),{'deleted':False,'token':0,'at':None})
                r={k:v for k,v in item['record'].items() if k!='children'}
                parent_number=h.get('parent_number',h['number'])
                r.update(warehouse=wh,parent_number=parent_number,number=ao.number(parent_number,wh),summary=child['summary'],deleted=state['deleted'],visibility_token=state['token'],visibility_at=state['at'])
                r['source_status']='已留存（导出前校验）' if child.get('source_sha256') in retained else '未留存'
                if state['deleted']!=bool(request.get('trash')):continue
                records.append(r);text=json.dumps(r,ensure_ascii=False).lower();terms=needle.split()
                match=all(t in text for t in terms) or any(all(t in text or t in sku for t in terms) for sku in child['search'])
                matches.append(match and (not start or r['day']>=start) and (not end or r['day']<=end) and (not request.get('day') or r['day']==request['day']) and (not request.get('store') or r['store']==request['store']) and (not request.get('warehouse') or wh==request['warehouse']))
            progress({'done':i+1,'total':len(heads)})
        with closing(repo.work.connect()) as db:
            after=ao.states(db);after_managed=execution.managed(db,(h['oid'] for h in parent_heads))
            after_children=execution.heads(db,[h for h in parent_heads if h['oid'] in after_managed]) if after_managed else []
        if parent_heads!=repo.headers() or visibility!=after or child_heads!=after_children or managed!=after_managed:raise ValueError('归档列表已更新，请刷新')
        return {'records':records,'matches':matches,'heads':heads}
    head=request['head']
    if kind=='detail':
        view=cached(path,cache,head,True,cancel)['projection']
        wh=head.get('warehouse')
        if wh:
            indices=[i for i,w in enumerate(view['warehouses']) if w==wh]
            for projection in ('rows','search','trace','warehouses'):
                view[projection] = [view[projection][i] for i in indices]
            meta=cached(path,cache,head,cancel=cancel)['record']
            view['summary']=next((c['summary'] for c in meta['children'] if c['warehouse']==wh),{'amount':0,'positive':0})
            view['head'].update(warehouse=wh,parent_number=view['head']['number'],number=ao.number(view['head']['number'],wh))
        with closing(repo.work.connect()) as db:state=ao.states(db).get((head['oid'],wh),{'deleted':False,'token':0})
        view['head'].update(deleted=state['deleted'],visibility_token=state['token'],current_revision=expected_current_revision(head))
        return view
    if kind=='trace_lifecycle':
        from history_trace import lifecycle_payload
        from order_lifecycle import tracking_snapshot
        data = cached(path,cache,head,True,cancel)['projection']
        source = [p for p in data['trace'] if not head.get('warehouse') or p['warehouse']==head['warehouse']]
        view = tracking_snapshot(path,head,cancel=cancel,fulfillment=True,trace=True)
        return lifecycle_payload(view, source)
    if kind=='trace_evidence':
        from history_trace import evidence
        checkpoint(cancel)
        frozen = evidence_cache or EvidenceCache(lambda: None)
        order = frozen.load(repo, head)
        sku = request.get('sku', '')
        return evidence(repo,order,request['scope'],sku,frozen.rows.get(sku),cancel)
    # Audit and formal export always retrieve and validate the source, not cache.
    order=execution.get_order(repo,head)
    if order is None or order['digest']!=head['digest']:raise ValueError('归档来源已变化，请刷新')
    if head.get('warehouse'):order={**order,'warehouse':head['warehouse']}
    if kind in ('form','form_export','attachments','source_export'):
        import history_forms,business_excel,source_archive
        if kind in ('form_export','source_export'):
            with closing(repo.work.connect()) as db:ao.require_active(db,head['oid'],head.get('warehouse'))
        if kind=='form_export' and request.get('scope')=='当时商品资料快照':raise ValueError('资料说明不是原表，请使用“下载商品资料原表”')
        if kind=='attachments':return history_forms.attachments(repo,order)
        if kind=='source_export':
            if not any(r[2]==request['sha'] for r in history_forms.attachments(repo,order)):raise ValueError('原文件不属于此签发快照')
            with closing(repo.work.connect()) as db:return source_archive.export(db,request['sha'],request['path'],cancel)
        if head.get('warehouse'):order={**order,'warehouse':head['warehouse']}
        if request.get('business_view'):
            import business_presenter as presenter
            rows=presenter.historical(repo,order,request['scope'],request.get('sku',''),cancel)
            headers=presenter.HEADERS
        else:
            rows=history_forms.form(repo,order,request['scope'],request.get('sku',''),cancel)
            headers=['核对项目','当时值','类型']
        if kind=='form_export':return business_excel.write(request['path'],[(request['scope'],headers,rows)],cancel)
        return rows
    if kind=='audit':
        field=request.get('field','概要')
        if field=='概要':return {k:v for k,v in order.items() if k!='payload'}|{'payload_fields':list(order['payload']),'result_fields':list(order['payload']['result']),'rows':len(order['payload']['result']['rows'])}
        if field=='商品':
            return next((d for d in order['payload']['result']['rows'] if d['E']==request.get('sku')),None)
        if field=='参数与来源':return {k:v for k,v in order['payload']['result'].items() if k not in ('rows','loaded','intake')}
        raise ValueError('未知审计范围')
    if kind=='audit_export':
        target=Path(request['path'])
        import uuid
        temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with temporary.open('x',encoding='utf-8') as f:f.write(wr.dumps(order))
            if cancel.is_set():raise InterruptedError('已取消')
            os.link(temporary,target)  # atomic publication, refuses overwrite
        finally:temporary.unlink(missing_ok=True)
        return str(target)
    raise ValueError('未知历史读取任务')


class AllocationSnapshot:
    """Match a probe to the last *accepted* result in this same reader.

    SQLite data_version is connection-local. The tracking reader already owns
    persistent read-only connections and detects replaced source files. Keep
    the version from BEFORE the read, so a concurrent commit cannot be lost.
    """
    def __init__(self, version):
        self.version = version
        self.previous = None

    def read(self, token, request, load):
        previous = request.get('_if_current')
        key = {k:v for k,v in request.items() if k != '_if_current'}
        version = self.version()
        if previous is not None and version is not None and self.previous == (previous, key, version):
            return None
        result = load()
        self.previous = (token, key, version) if version is not None else None
        return result


class TrackingChanged(str):
    """A read exhausted its snapshot retries. No business operation failed."""


def worker_main(conn,cancel,path,cache):
    from tracking_query import Query, _SnapshotChanged
    tracking = Query(path, cache)
    evidence_cache = EvidenceCache(tracking._version)
    allocations = AllocationSnapshot(tracking._version)
    try:
        while True:
            task=conn.recv()
            if task is None:break
            token,request=task
            try:
                def progress(value):
                    conn.send((token, 'progress', value))
                if request['kind'] == 'daily_batch' and not request.get('all_matched'):
                    result = tracking.read(request, cancel, progress)
                elif request.get('kind') == 'jst_results' and '_if_current' in request:
                    result = allocations.read(token, request, lambda:
                        execute(path, cache, request, cancel, progress, evidence_cache=evidence_cache))
                    if result is None:
                        conn.send((token,'done',None))
                        continue
                else:
                    result = execute(path, cache, request, cancel, progress, evidence_cache=evidence_cache)
                conn.send((token,'done',result))
            except _SnapshotChanged as exc:conn.send((token,'error',TrackingChanged(str(exc))))
            except Exception as exc:conn.send((token,'error',str(exc)))
            gc.collect()
    except (EOFError,BrokenPipeError):pass
    finally:
        tracking.close()
        conn.close()


def signed_export_notice(path, head):
    """Check the live warehouse pointer without reading the signed product snapshot."""
    warehouse = head.get('warehouse')
    if not warehouse:
        return ''
    with closing(wr.read_connection(path)) as db:
        state = execution.state(db, head['oid'], warehouse)
        if state is None:
            parent = db.execute('SELECT current FROM normal_orders WHERE oid=?', (head['oid'],)).fetchone()
            if parent is None:
                raise ValueError('找不到原签发单，请返回订单跟踪重新查询。')
            source = current = parent[0]
        else:
            if state['state'] != 'active' or head.get('execution_epoch', state['epoch']) != state['epoch']:
                raise ValueError('本仓单已移除或重新启用，请返回订单跟踪重新查询。')
            source, current = state['source_revision'], state['child_revision']
    if head['revision'] == source:
        return ''
    selected = head.get('child_revision') or head['revision']
    return (f"{head['number']} · {warehouse} 当前为 V{current:03d}，正在查看历史签发 V{selected:03d}。"
            f"\n需要最新签发单请取消后重新查询。仍要导出历史版 V{selected:03d} 吗？")


def read_for_export(repo,head,progress=None,cancel=None):
    import engine
    engine.checkpoint(cancel)
    if progress:progress('读取并校验历史签发快照…')
    order=execution.get_order(repo,head,view='export',progress=progress or (lambda _:None))
    engine.checkpoint(cancel)
    return order
