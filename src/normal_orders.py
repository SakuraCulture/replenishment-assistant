"""One current normal order per day/store, immutable revisions and atomic draft save."""
from io_stages import timed
import copy,hashlib,json,sqlite3,uuid,time
from work_admission import formal, shared
from runtime_support import checkpoint,CommitProgress
from contextlib import closing
from datetime import date
from urllib.parse import quote
import work_repository as wr
import storage_chunks as chunks
import new_product_focus as focus
from version_info import MODEL_VERSION
from io_stages import stage, trace
from export_progress import RowProgress,prefixed
from lifecycle_routes import schema as route_schema
import signing_row_blocks

RESULT_DIGEST_EXCLUSIONS = ('created', 'task', 'version')
ORDER_COLUMNS = 'day,store,kind,oid,number,current'


def has_legacy_order_key(db):
    return [row[1] for row in db.execute('PRAGMA table_info(normal_orders)') if row[5]] == ['day', 'store', 'kind']


def needs_order_header_backup(db):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='normal_orders'").fetchone()
    prior = db.execute("SELECT sql FROM sqlite_master WHERE name='normal_orders_standard_key'").fetchone()
    return not exists or has_legacy_order_key(db) or bool(prior and "'opening'" not in prior[0])


def order_header_schema(db):
    """Keep legacy uniqueness while allowing multiple material batches per store/day."""
    definition = ('day TEXT NOT NULL,store TEXT NOT NULL,kind TEXT NOT NULL,'
                  'oid TEXT NOT NULL PRIMARY KEY,number TEXT NOT NULL UNIQUE,current INTEGER NOT NULL')
    if has_legacy_order_key(db):
        db.execute(f'CREATE TABLE normal_orders_upgrade({definition})')
        db.execute(f'INSERT INTO normal_orders_upgrade({ORDER_COLUMNS}) SELECT {ORDER_COLUMNS} FROM normal_orders')
        db.execute('DROP TABLE normal_orders')
        db.execute('ALTER TABLE normal_orders_upgrade RENAME TO normal_orders')
    else:
        db.execute(f'CREATE TABLE IF NOT EXISTS normal_orders({definition})')
    predicate = "kind NOT IN ('material','policy','opening')"
    old = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='normal_orders_standard_key'").fetchone()
    if old and predicate not in old[0]:
        db.execute('DROP INDEX normal_orders_standard_key')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS normal_orders_standard_key ON normal_orders(day,store,kind) WHERE '+predicate)
    db.execute('CREATE INDEX IF NOT EXISTS normal_orders_business_lookup ON normal_orders(day,store,kind)')


def fingerprint(result,new_focus=None):
    business=copy.deepcopy(result)
    # Exact root-only nonbusiness whitelist. Original snapshot retains these fields.
    for key in RESULT_DIGEST_EXCLUSIONS:business.pop(key,None)
    if new_focus is not None:business={'result':business,'new_focus':focus.validate(new_focus)['revision']}
    return hashlib.sha256(wr.dumps(business).encode()).hexdigest()


@timed
def fingerprint_owned(result,new_focus=None,*,verified_size=None):
    """Same canonical digest; caller exclusively owns the decoded, unmodified tree."""
    business={k:v for k,v in result.items() if k not in RESULT_DIGEST_EXCLUSIONS}
    if new_focus is not None:business={'result':business,'new_focus':focus.validate(new_focus)['revision']}
    # A fully checked, bounded on-disk snapshot permits the same canonical
    # encoder as fingerprint() without copying the decoded result tree.
    if verified_size is not None and verified_size <= 24 * 1024**2:
        if verified_size > 8 * 1024**2:
            from adaptive_resources import Budget
            if not Budget().restore_fits(verified_size):
                from encoding_store import digest
                return digest(business)
        try:return hashlib.sha256(wr.dumps(business).encode()).hexdigest()
        except MemoryError:pass
    from encoding_store import digest
    return digest(business)


def encode(value,db):
    binding=fingerprint_owned(value['result'],value.get('new_focus')) if isinstance(value,dict) and isinstance(value.get('result'),dict) else None
    return chunks.put(db,chunks.prepare(value,binding=binding))
def decode(value,db=None):return chunks.load(value,db)

def item_id(oid,sku):
    try:namespace=uuid.UUID(oid)
    except ValueError:namespace=uuid.uuid5(uuid.NAMESPACE_URL,oid)
    return uuid.uuid5(namespace,sku).hex


def revision_diff(old,new):
    """Ordered added/removed and per-field changes, including non-quantity evidence."""
    before={d['E']:d for d in old['rows']} if old else {};after={d['E']:d for d in new['rows']}
    added=[{'sku':s,'name':after[s].get('D'),'candidate':after[s].get('_candidate_qty')} for s in after if s not in before]
    removed=[{'sku':s,'name':before[s].get('D'),'candidate':before[s].get('_candidate_qty')} for s in before if s not in after]
    changed=[]
    for s,d in after.items():
        if s not in before:continue
        # Same canonical comparison as the field-by-field fallback, but serialize
        # an unchanged row twice instead of every one of its fields twice.
        # Plain dict equality would conflate 0/False/0.0 and is not equivalent.
        if wr.dumps(before[s])==wr.dumps(d):continue
        keys=list(before[s])+[k for k in d if k not in before[s]]
        fields={k:{'before_present':k in before[s],'after_present':k in d,'before':before[s].get(k),'after':d.get(k)} for k in keys if (k in before[s])!=(k in d) or wr.dumps(before[s].get(k))!=wr.dumps(d.get(k))}
        if fields:changed.append({'sku':s,'name':d.get('D'),'fields':fields})
    return {'added':added,'removed':removed,'changed':changed,'old_settings':old.get('effective_settings') if old else None,'new_settings':new.get('effective_settings'),'old_sources':old.get('sources') if old else None,'new_sources':new.get('sources')}


def read_repository(path):
    """Open existing signed orders for reading without initializing storage."""
    return Repository.from_existing_work(wr.Repository.open_existing(path, read_only=True))


def revision_source(db, day, store, revision=None):
    """Locate the original manifest. The caller verifies it before using its payload."""
    row = db.execute("SELECT oid,number,current FROM normal_orders WHERE day=? AND store=? AND kind='normal_model'", (day, store)).fetchone()
    if row is None:
        return None
    oid, number, current = row
    rev = current if revision is None else revision
    data = db.execute('SELECT digest,saved,payload FROM normal_revisions WHERE oid=? AND revision=?', (oid, rev)).fetchone()
    if data is None:
        raise ValueError('归档修订不存在')
    digest, saved, blob = data
    return {'oid':oid,'number':number,'day':day,'store':store,'revision':rev,'current_revision':current,'digest':digest,'saved':saved,'payload':blob}


class Repository:
    def __init__(self, work, *, backup_progress=lambda _: None):
        self.work=work
        with closing(work.writer()) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                if needs_order_header_backup(db):
                    from schema_backup import backup
                    backup(work.path,'before-normal-orders.',backup_progress)
                order_header_schema(db)
            with db:db.executescript('''
                CREATE TABLE IF NOT EXISTS normal_revisions(oid TEXT NOT NULL,revision INTEGER NOT NULL,digest TEXT NOT NULL,saved TEXT NOT NULL,payload BLOB NOT NULL,PRIMARY KEY(oid,revision));
                CREATE TABLE IF NOT EXISTS normal_events(id INTEGER PRIMARY KEY AUTOINCREMENT,at TEXT NOT NULL,oid TEXT,revision INTEGER,action TEXT NOT NULL,detail TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS normal_event_delivery ON normal_events(oid,revision,id) WHERE action='带号导出';
                CREATE TABLE IF NOT EXISTS normal_work_revisions(revision TEXT PRIMARY KEY,day TEXT NOT NULL,payload BLOB NOT NULL);
            ''')

    @classmethod
    def from_existing_work(cls,work):
        repo=cls.__new__(cls);repo.work=work
        return repo

    def get(self,day,store,revision=None,*,view=None,progress=lambda _:None,export_io=False):
        with closing(self.work.connect()) as db:
            source=revision_source(db,day,store,revision)
            if source is None:return None
            blob,digest=source['payload'],source['digest']
            fields={'export':[('result','rows'),('result','summary'),('result','store'),('result','store_name'),('new_focus',)],'review':[('result','summary'),('result','effective_settings'),('result','sources'),('new_focus',)]}
            if view is not None and view not in fields:raise ValueError('未知归档读取范围')
            if view:
                parts=chunks.load(blob,db,paths=fields[view],binding=digest,progress=progress)
                payload={'result':{path[1]:value for path,value in parts.items() if path[0]=='result'},'new_focus':parts.get(('new_focus',))}
            else:
                bounded=False
                if export_io:
                    from adaptive_resources import Budget
                    resources=Budget();bounded=not resources.restore_fits(chunks.require_manifest(blob)['size'])
                    progress('导出快照资源自适应：'+('逐块读取' if bounded else '完整解析')+'；'+resources.description())
                proof = []
                payload=chunks.load(blob,db,binding=digest,progress=progress,bounded=bounded,verified_business=proof)
                if not proof and fingerprint_owned(payload['result'],payload.get('new_focus'))!=digest:raise ValueError('归档快照校验失败')
            return {**source,'payload':payload}

    def head(self,day,store):
        with closing(self.work.connect()) as db:
            row=db.execute("SELECT o.day,o.store,o.oid,o.number,o.current,r.digest,r.saved FROM normal_orders o JOIN normal_revisions r ON o.oid=r.oid AND o.current=r.revision WHERE o.day=? AND o.store=? AND o.kind='normal_model'",(day,store)).fetchone()
        return dict(zip(('day','store','oid','number','revision','digest','saved'),row)) if row else None

    def headers(self, *, order_kind='normal_model'):
        condition = {'normal_model': "o.kind NOT IN ('material','policy','opening')", 'material': "o.kind='material'",
                     'policy': "o.kind='policy'", 'opening': "o.kind='opening'", 'all': '1'}[order_kind]
        with closing(self.work.connect()) as db:
            rows=db.execute('SELECT o.day,o.store,o.oid,o.number,o.current,r.digest,r.saved,o.kind FROM normal_orders o JOIN normal_revisions r ON o.oid=r.oid AND o.current=r.revision WHERE '+condition+' ORDER BY o.day DESC,o.store,o.rowid').fetchall()
        return [dict(zip(('day','store','oid','number','revision','digest','saved'),r[:7]),
                     **({'kind':r[7]} if r[7] in ('material','policy','opening') else {})) for r in rows]

    def list(self):
        records=[]
        for head in self.headers():
            order=self.get(head['day'],head['store'],head['revision']);result=order['payload']['result']
            records.append({'day':head['day'],'store':head['store'],'number':head['number'],'revision':head['revision'],'saved':head['saved'],'name':result['store_name'],'summary':result['summary']})
        return records

    def events(self,oid=None):
        with closing(self.work.connect()) as db:
            rows=db.execute('SELECT at,oid,revision,action,detail FROM normal_events'+(' WHERE oid=?' if oid else '')+' ORDER BY id DESC',(oid,) if oid else ()).fetchall()
        return [{'at':t,'oid':o,'revision':r,'action':a,'detail':wr.loads(d)} for t,o,r,a,d in rows]

    def log(self,order,action,detail):
        with closing(self.work.writer()) as db,db:
            import deletion_barrier
            db.execute('BEGIN IMMEDIATE');deletion_barrier.require(db,order['oid'],order.get('warehouse') or detail.get('warehouse'))
            db.execute('INSERT INTO normal_events(at,oid,revision,action,detail) VALUES(?,?,?,?,?)',(wr.now(),order['oid'],order['revision'],action,wr.dumps(detail)))

    @formal
    @timed
    def confirm(self,payload,codes,expected_job,expected_orders,*,progress=lambda _:None,headers_only=False,cancel=None,prepared_heads=None,warehouses=None):
        from encoding_store import Store
        with Store(self.work.path,progress) as store:
            try:
                return self._confirm(payload,codes,expected_job,expected_orders,progress=progress,
                    headers_only=headers_only,cancel=cancel,prepared_heads=prepared_heads,warehouses=warehouses,store=store)
            finally:
                store.signing_links = None

    def _confirm(self,payload,codes,expected_job,expected_orders,*,progress,headers_only,cancel,prepared_heads,warehouses,store):
        notify=progress
        def progress(message):
            checkpoint(cancel);notify(message);checkpoint(cancel)
        store.progress=progress
        checkpoint(cancel)
        day=payload['day'];date.fromisoformat(day)
        if day!=wr.today():raise ValueError('只能确认当前业务日期；历史只读，跨天请新建今日作业')
        if payload.get('schema')!=1 or payload.get('model_version')!=MODEL_VERSION:raise ValueError('作业或模型版本不兼容，请重新计算')
        if not codes or len(codes)!=len(set(codes)):raise ValueError('请选择互不重复的门店')
        import warehouse_execution as execution
        selected_warehouses={}
        choice=warehouses if warehouses is not None else payload.get('execution_warehouses')
        from preissue import signing_result, validate_payload, verify_order_scope
        from store_consumables import current_codes
        from fulfillment_io_policy import current as io_settings
        from admission import verify_result
        links = None
        if io_settings(self.work.path).archive:
            from signing_sources import Links
            links = store.signing_links = Links(self.work.path, store, cancel)
        else:
            validate_payload(payload,codes,cancel=cancel)
        restricted = current_codes(self.work.path)
        adjusted = {}
        for index,s in enumerate(codes, 1):
            checkpoint(cancel)
            if links is not None:
                progress(f'核对签发依据 {index}/{len(codes)} 店 · {s}')
                validate_payload(payload,(s,),cancel=cancel)
            if payload['states'].get(s,{}).get('state')!='已完成' or payload.get('input_dirty'):raise ValueError('门店结果失效或未完成：'+s)
            r=payload['results'][s]
            verify_order_scope(r, restricted)
            from result_semantics import summarize
            if summarize(r['rows'])!=r['summary']:raise ValueError('门店汇总与明细不一致，请重新计算：'+s)
            if r.get('store')!=s or any(d.get('B')!=s for d in r['rows']):raise ValueError('门店结果混入其他门店')
            if len({d['E'] for d in r['rows']})!=len(r['rows']):raise ValueError('门店商品编码不唯一')
            old = self.head(day, s) if expected_orders.get(s) else None
            final = signing_result(r, day, restricted=restricted, signed_digest=old['digest'] if old else None,
                                   new_focus=payload.get('new_focus'), cancel=cancel)
            if final is not r:
                adjusted[s] = r = final
            if links is not None:
                focus.require_for(payload.get('new_focus'),day,(r,))
                with closing(self.work.connect()) as db:
                    verify_result(db,r,required=bool(payload.get('admission_required')))
            available=execution.warehouses({'result':r,'new_focus':payload.get('new_focus')})
            selected=available if choice is None else choice.get(s,[])
            if not selected or len(selected)!=len(set(selected)) or any(w not in available for w in selected):raise ValueError('请选择本轮有效的执行仓：'+s)
            selected_warehouses[s]=list(selected)
        del r
        if adjusted:
            from scheduled_snapshots import ordered
            current = payload['results']
            payload = {**payload, 'results': ordered(tuple(current), adjusted, current)}
        info=wr.summary(payload)
        if links is None:
            focus.require_for(payload.get('new_focus'),day,(payload['results'][s] for s in codes))
        import deletion_barrier
        from scheduled_snapshots import result_in_transaction
        result_guard=deletion_barrier.basis(payload)
        # Freeze preparation outside the write transaction. Compare every revision
        # again inside BEGIN IMMEDIATE before publishing any prepared content.
        with closing(self.work.connect()) as db:
            planned_job=db.execute('SELECT revision,digest FROM jobs WHERE day=?',(day,)).fetchone()
            if links is None:
                for s in codes:verify_result(db,payload['results'][s],required=bool(payload.get('admission_required')))
            deletion_barrier.validate(db,result_guard)
            planned={}
            planned_children={}
            for s in codes:
                planned[s]=db.execute("SELECT o.oid,o.number,o.current,r.digest,r.saved FROM normal_orders o JOIN normal_revisions r ON o.oid=r.oid AND o.current=r.revision WHERE o.day=? AND o.store=? AND o.kind='normal_model'",(day,s)).fetchone()
                planned_children[s]={w:execution.state(db,planned[s][0],w) for w in selected_warehouses[s]} if planned[s] else {}
        # The writer owns the complete draft and all imported block references.
        # The optional helper receives one store at a time and cannot write SQLite.
        from signing_encoding import Lane, encode_store, encoded_size
        with stage('完整草稿锁前编码'):
            prepared_info,work_pack,digest=wr.prepare_job(day,payload,progress,store=store)
        stamp=wr.now()
        changed_job=not planned_job or planned_job[1]!=digest
        work_revision=uuid.uuid4().hex if changed_job else planned_job[0]
        focus_revision=focus.validate(payload['new_focus'])['revision'] if payload.get('new_focus') is not None else None
        prepared=[];heads=[];reused={};publications={};legacy={}

        checked_sources = {}
        def plan(index, s, db):
            result=payload['results'][s];current=planned[s]
            if links is not None and s in links.saved and prepared_info.get('_operating'):
                from operating_data.publication import evidence
                checked_sources[s] = copy.deepcopy(evidence(result,store=s))
            if current:
                oid,number,prev,old_digest,saved=current
            else:
                oid=str(uuid.uuid4());number='BH-'+day.replace('-','')+'-'+quote(s,safe='')+'-ZC';prev=0;saved=stamp
            selected = selected_warehouses[s]
            head={'oid':oid,'number':number,'day':day,'store':s,'revision':prev+1}
            store_progress = prefixed(progress, f'门店 {index}/{len(codes)} · {s}')
            with stage('校验门店业务指纹',store_progress):
                h=signing_row_blocks.source_digest(work_pack,head,selected,focus_revision) or fingerprint_owned(result,payload.get('new_focus'))
            same=bool(current and old_digest==h);rev=prev if same else prev+1
            if same and changed_job:
                signing_row_blocks.find(work_pack,store,work_revision,head,selected,result['rows'],cancel)
            head.update(revision=rev,current_revision=rev,digest=h,saved=saved if same else stamp)
            if current:
                legacy[s]=execution.prepare_parent(db,oid,store,progress,cancel)
            previous = {h['warehouse']:h for h in execution.heads(db,[head])} if current else {}
            targets = [w for w in selected if not (previous.get(w, {}).get('snapshot_digest') and
                                                    previous[w]['digest']==h)]
            source = signing_row_blocks.find(work_pack,store,work_revision,head,selected,result['rows'],cancel) if not same or targets else None
            from draft_spool import native
            record={'schema':1,'model_version':MODEL_VERSION,'work_revision':work_revision,'result':result,
                    'preset':native(payload.get('store_presets',{}).get(s)),'new_focus':payload.get('new_focus'),
                    'item_ids':{d['E']:item_id(oid,d['E']) for d in result['rows']}}
            return head, previous, source, (record, h, not same, targets, focus_revision, index), store_progress

        def retain(job, encoded):
            head, previous, source, work, _ = job
            s = head['store']
            parent, children = encoded
            records = publications[s] = {}
            if bool(parent) != work[2] or list(children) != work[3] or (parent and parent.binding != head['digest']):
                raise wr.Conflict('归档内容与门店、分仓范围或修订不一致：'+s)
            if parent is not None:
                prepared.append((s, head['oid'], head['number'], head['revision'], head['digest'],
                                 parent, work[0]['result']['summary']))
                if source is not None:
                    reused[s]=(source,None)
            expected = []
            for warehouse in selected_warehouses[s]:
                old = previous.get(warehouse)
                child = children.get(warehouse)
                if child is None or old and old.get('snapshot_digest')==child.binding:
                    expected.append(old)
                    continue
                expected.append(execution._head(head,warehouse,head['revision'],head['digest'],
                                               head['saved'],(old or {}).get('child_revision',0)+1,child.binding))
                records[warehouse] = child
                if source is not None:
                    reused[s]=(source,signing_row_blocks.child_identity(expected[-1]))
            head['warehouse_heads']=expected
            heads.append(head)
            progress(RowProgress(f'准备正常单：{len(heads)} / {len(codes)} 家 · 正在归档，等待整批提交',len(heads),len(codes)))

        def encode_local(job):
            try:
                return encode_store(job[3],store,job[4],job[2],cancel)
            except wr.Conflict as exc:
                head = job[0]
                where = signing_row_blocks.location(head, '、'.join(selected_warehouses[head['store']]))
                raise wr.Conflict(f'{where}：{exc}') from exc

        parallel = 0
        with stage('所选门店锁前编码'), closing(self.work.connect()) as db, Lane(self.work.path, store, cancel, progress) as lane:
            remaining = iter(enumerate(codes, 1))
            for index,s in remaining:
                checkpoint(cancel)
                job = plan(index, s, db)
                can_share = (index < len(codes) and job[2] is None and (job[3][2] or job[3][3])
                             and (links is None or links.bound(s) is None)
                             and lane.fits(encoded_size(work_pack, s)))
                if can_share and lane.send(job[3]):
                    parallel += 1
                    other = plan(*next(remaining), db)
                    outcome = encode_local(other)
                    try:
                        matched = lane.receive(index)
                    except MemoryError:
                        lane.close()
                        lane.allowed = False
                        progress('第二路内存不足，沿原门店切回 1 路编码')
                        trace('第二路内存不足，退回单路', ordinal=index)
                        matched = encode_local(job)
                    retain(job, matched)
                    retain(other, outcome)
                    del other, outcome, matched
                else:
                    retain(job, encode_local(job))
                del job
            present=signing_row_blocks.existing(db,reused,day)
        trace('签发归档锁前编码路数', stores=len(codes), helper_stores=parallel, lanes=2 if parallel else 1)
        from operating_data.publication import signing
        adoption=signing(self.work.path,day,prepared_info.get('_operating'),payload,heads,
                         publications,changed_job,planned_job,digest,progress,cancel,prepared_evidence=checked_sources)
        adoption.remember(info)
        # Export recovery can persist these exact planned identities before the
        # transaction starts. Their existence is still checked against the DB;
        # preparing an identity never constitutes successful signing.
        if prepared_heads is not None:
            prepared_heads([dict(h, work_revision=work_revision) for h in heads])
        if changed_job or prepared:chunks.backup_before_write(self.work.path,progress,cancel=cancel)
        checkpoint(cancel)
        pending = (work_pack.size if changed_job or prepared else 0) + sum(p[5].size for p in prepared)
        pending += sum(c.size for items in publications.values() for c in items.values())
        trace('归档申请写入', size=pending)
        with shared.payload(pending),closing(self.work.writer(timeout=.1)) as db,db:
            trace('归档取得写入准入')
            lock_wait = time.perf_counter()
            progress('等待归档写锁（可取消）…')
            db.execute('PRAGMA busy_timeout=100');deadline=time.monotonic()+10
            while True:
                checkpoint(cancel)
                try:db.execute('BEGIN IMMEDIATE');break
                except sqlite3.OperationalError as exc:
                    if 'locked' not in str(exc).lower() or time.monotonic()>=deadline:raise
            lock_acquired = time.perf_counter()
            trace('归档事务取得写锁')
            progress('已取得写锁，校验修订并准备事务内容（可取消）…')
            checkpoint(cancel)
            # Guard the complete day payload again under the commit lock: a
            # deletion during preparation must not revive an unselected store.
            deletion_barrier.validate(db,result_guard)
            from store_links import require
            require(db,codes)
            latest_restricted = current_codes(self.work.path)
            if latest_restricted != restricted:
                for s in codes:
                    from preissue import ordinary_scope
                    checked = result_in_transaction(payload['results'],s,db)
                    verify_order_scope(checked, latest_restricted)
                    if ordinary_scope(checked, latest_restricted) is not checked:
                        raise wr.Conflict('耗材分类已变化，请重新核对签发范围：'+s)
            for s in codes:
                # A pinned result will also be read under this exact write
                # transaction during warehouse publication below. Check admission
                # against that read once, before any of its warehouses is issued.
                if links is None or s not in links.saved:
                    verify_result(db,result_in_transaction(payload['results'],s,db),required=bool(payload.get('admission_required')))
            old=db.execute('SELECT revision,digest FROM jobs WHERE day=?',(day,)).fetchone()
            if (old[0] if old else None)!=expected_job or old!=planned_job:
                first=heads[0];where=signing_row_blocks.location(first,'、'.join(selected_warehouses[first['store']]))
                raise wr.Conflict(f'当天草稿已被另一窗口更新，请重新查看并确认（本批首单 {where}）')
            # Compare all expected revisions before any mutation.
            for s in codes:
                from archive_orders import require_active
                if planned[s]:
                    for warehouse in selected_warehouses[s]:
                        child_state=execution.state(db,planned[s][0],warehouse)
                        if not child_state or child_state['state']!='not_participating':require_active(db,planned[s][0],warehouse)
                        elif __import__('archive_orders').states(db).get((planned[s][0],warehouse),{}).get('deleted'):raise wr.Conflict('所选仓单在回收站，请先恢复')
                        if execution.state(db,planned[s][0],warehouse)!=planned_children[s][warehouse]:
                            where=signing_row_blocks.location(next(h for h in heads if h['store']==s),warehouse)
                            raise wr.Conflict(f'所选仓单已被其他窗口更改，请重新核对：{where}')
                current=db.execute("SELECT current FROM normal_orders WHERE day=? AND store=? AND kind='normal_model'",(day,s)).fetchone()
                current_revision=current[0] if current else None
                if current_revision!=expected_orders.get(s) or current_revision!=(planned[s][2] if planned[s] else None):
                    where=signing_row_blocks.location(next(h for h in heads if h['store']==s),'、'.join(selected_warehouses[s]))
                    raise wr.Conflict(f'正常单已更新，请重新查看差异：{where}')
            trace('归档完成版本校验')
            checked_rows=signing_row_blocks.verify(db,work_pack,work_revision,heads,{v[0]:v[5] for v in prepared},
                                                    publications,reused,present,changed_job,cancel)
            if links is not None:
                checked_rows |= links.recheck(db)
            # Legacy parents already represented both warehouses. Convert them
            # before changing their global calculation revision, then pin only
            # the explicitly selected child heads to the new result.
            for s in codes:
                if planned[s]:execution.ensure_parent(db,planned[s][0],progress=progress,cancel=cancel,prepared=legacy[s])
            if changed_job or prepared:compressed=chunks.put(db,work_pack,cancel=cancel,checked_rows=checked_rows)
            if changed_job:
                if old:db.execute('INSERT OR IGNORE INTO normal_work_revisions SELECT revision,day,payload FROM jobs WHERE day=?',(day,))
                db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET revision=excluded.revision,digest=excluded.digest,saved=excluded.saved,summary=excluded.summary,payload=excluded.payload',(day,work_revision,digest,stamp,wr.dumps(info),compressed))
            for s,oid,number,rev,h,encoded,summary in prepared:
                checkpoint(cancel)
                if not planned[s]:
                    db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',(day,s,'normal_model',oid,number,rev))
                # Keep the issue's complete input/config draft even after later ordinary draft saves.
                db.execute('INSERT OR IGNORE INTO normal_work_revisions SELECT revision,day,payload FROM jobs WHERE day=?',(day,))
                db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,rev,h,stamp,chunks.put(db,encoded,cancel=cancel,checked_rows=checked_rows)))
                db.execute('UPDATE normal_orders SET current=? WHERE oid=?',(rev,oid))
                if payload.get('lifecycle_flow',1)>=2:
                    route_schema(db)
                    db.execute('INSERT OR REPLACE INTO lifecycle_routes VALUES(?,?,2)',(oid,rev))
                db.execute('INSERT INTO normal_events(at,oid,revision,action,detail) VALUES(?,?,?,?,?)',(stamp,oid,rev,'确认归档' if rev==1 else '同日覆盖修订',wr.dumps({'number':number,'day':day,'store':s,'summary':summary,'previous_revision':rev-1 or None})))
            trace('归档完成父单写入')
            for head in heads:
                s=head['store']
                result=result_in_transaction(payload['results'],s,db)
                if links is not None and s in links.saved:
                    verify_result(db,result,required=bool(payload.get('admission_required')))
                    if s in checked_sources:
                        from operating_data.publication import evidence
                        if evidence(result,store=s) != checked_sources[s]:
                            raise wr.Conflict('提交前门店经营依据已变化，请核对：'+s)
                record={'schema':1,'model_version':MODEL_VERSION,'work_revision':work_revision,
                         'result':result,'preset':payload.get('store_presets',{}).get(s),
                        'new_focus':copy.deepcopy(payload.get('new_focus')),
                         'item_ids':{d['E']:item_id(head['oid'],d['E']) for d in result['rows']}}
                try:
                    execution.publish(db,head['oid'],head['revision'],head['digest'],head['saved'],record,selected_warehouses[s],progress,cancel,prepared=publications[s],checked_rows=checked_rows,
                                      verified_size=links.bound(s) if links else None)
                except wr.Conflict as exc:
                    if s not in reused:raise
                    raise wr.Conflict(f'{reused[s][0].location}：{exc}') from exc
                head['warehouse_heads']=[h for h in execution.heads(db,[head]) if h['warehouse'] in selected_warehouses[s]]
                if result.get('holiday_scene'):
                    from holiday_scenes import publish as publish_scenes
                    publish_scenes(db,result,head['warehouse_heads'],day)
                if result.get('daily_policy'):
                    from policy_progress import publish
                    publish(db,result,head['warehouse_heads'],day)
            result=record=None
            adoption.attach(db)
            progress('事务内容准备完成，检查最终取消请求…')
            checkpoint(cancel)
            # Linearization boundary: after this check, commit must finish or fail.
            # Never interrupt SQLite COMMIT or kill its process.
            notify(CommitProgress(True))
            commit_start = time.perf_counter()
            db.commit()
            committed = time.perf_counter()
        trace('归档已提交')
        notify(CommitProgress(False))
        trace('归档等待写锁', seconds=lock_acquired-lock_wait)
        trace('归档持锁到提交前', seconds=commit_start-lock_acquired)
        trace('归档实际提交', seconds=committed-commit_start)
        adoption.acknowledge()
        self.verify_issued(heads,progress=notify)
        if headers_only:return heads
        with stage('读取并验证签发快照',notify):return [{**self.get(day,h['store'],h['revision'],progress=notify),**({'warehouse_heads':h['warehouse_heads']} if choice is not None else {})} for h in heads]

    @timed
    def verify_issued(self,heads,*,progress=lambda _:None):
        """Read back exact committed identities, without loading result payloads."""
        with closing(self.work.connect()) as db:
            db.execute('BEGIN')
            from archive_orders import require_active
            for head in heads:
                progress('核对已提交签发记录：'+head['store'])
                row=db.execute('SELECT o.day,o.store,o.number,r.digest FROM normal_orders o JOIN normal_revisions r ON r.oid=o.oid WHERE o.oid=? AND r.revision=?',(head['oid'],head['revision'])).fetchone()
                if row!=(head['day'],head['store'],head['number'],head['digest']):
                    raise ValueError('提交后签发记录身份未核实，请按诊断记录核对，不能重新签发：'+head['store'])
                for child in head.get('warehouse_heads',[]):
                    import warehouse_execution
                    warehouse_execution.validate(db,child)
