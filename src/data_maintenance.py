"""Previewed permanent removal of selected warehouse orders, in one transaction.

Legacy parent-only callers retain the complete store/day scope. Warehouse-aware
callers remove exact child histories and project shared records; sibling frozen
identities and referenced immutable source files survive. Not forensic wiping.
"""
import copy, hashlib, sqlite3, uuid, re, zlib, tempfile, time
from pathlib import Path
from contextlib import closing
import work_repository as wr
import storage_chunks as chunks
import normal_orders as orders
import archive_orders as archive
from priority_list import CATALOG_SOURCE, scope_catalog_summary
from runtime_support import checkpoint,CommitProgress
from export_progress import RowProgress
import maintenance_storage as storage

def tables(db):return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
def digest(value):return hashlib.sha256(wr.dumps(value).encode()).hexdigest()

def snapshot(db,oids,cancel=None,progress=lambda _:None,inspect=False,*,selected=None):
    available=tables(db);parents=[];evidence=storage.EvidenceDigest();external=[];related_docs=set();blockers=[];tasks=[]
    executed=set()
    for oid in oids:
        checkpoint(cancel)
        row=db.execute('SELECT day,store,number,current FROM normal_orders WHERE oid=?',(oid,)).fetchone()
        if not row:raise wr.Conflict('订单已删除或变化，请刷新')
        day,store,number,current=row
        raw=db.execute('SELECT digest,payload FROM normal_revisions WHERE oid=? AND revision=?',(oid,current)).fetchone()
        with closing(sqlite3.connect(':memory:')) as scratch:
            editor=storage.Editor(db,scratch,progress,cancel);manifest=chunks.require_manifest(raw[1])
            if manifest.get('binding')!=raw[0] or editor.checksum(manifest['tree'])!=(manifest['digest'],manifest['size']):raise ValueError('归档快照校验失败')
            tree=manifest['tree']
            found=set()
            def rows(node):
                for part in node[1] if node[0]=='array' else [node]:
                    checkpoint(cancel)
                    for item in editor.value(part):found.add(archive.warehouse(item))
                return node
            editor.update(tree,('result','rows'),rows)
            whs=[w for w in (*archive.WAREHOUSES,archive.LEGACY) if w in found]
            name=editor.get(tree,('result','store_name'),store)
        parents.append(dict(oid=oid,day=day,store=store,number=number,revision=current,digest=raw[0],warehouses=whs,name=name))
        progress(RowProgress('核对订单范围',len(parents),len(oids)))
        if 'purchase_link_index' in available:
            related_docs.update(r[0] for r in db.execute('SELECT docid FROM purchase_link_index WHERE oid=?',(oid,)))
    if {'jst_locks','lifecycle_versions'} & available:
        from jst_order_guards import saved_execution_reason
        if selected is None:
            from warehouse_execution import heads
            execution_heads=heads(db,parents,with_names=False)
        else:
            execution_heads=selected
        for head in execution_heads:
            checkpoint(cancel);reason=saved_execution_reason(db,head)
            if reason:
                executed.add((head['oid'],head['warehouse']))
                external.append(head['number']+'：'+reason)
    pairs=None if selected is None else {(h['oid'],h['warehouse']) for h in selected}
    if 'purchase_versions' in available:
        for did,raw in db.execute('SELECT docid,payload FROM purchase_versions'):
            if any(link['head']['oid'] in oids for r in wr.loads(raw).get('rows',[]) for link in r.get('links',[])):related_docs.add(did)
    if related_docs:
        for did in related_docs:
            linked={r[0] for r in db.execute('SELECT oid FROM purchase_link_index WHERE docid=?',(did,))}
            for raw, in db.execute('SELECT payload FROM purchase_versions WHERE docid=?',(did,)):
                linked.update(link['head']['oid'] for r in wr.loads(raw).get('rows',[]) for link in r.get('links',[]))
            # Other links are retained and pruned by exact oid at commit.
            evidence.extend(['purchase_versions',list(r)] for r in db.execute('SELECT * FROM purchase_versions WHERE docid=? ORDER BY version',(did,)))
    ax=[]
    if 'ax' in [r[1] for r in db.execute('PRAGMA database_list')]:
        for id,state,raw in db.execute('SELECT id,state,payload FROM ax.ax_workflows ORDER BY rowid'):
            job=wr.loads(raw);matched=[i for i in job['items'] if (i.get('head') or i.get('basis') or {}).get('oid') in oids]
            if not matched:continue
            from aoxiang_workflow_state import deletion_issue,can_end_local,original_pending
            affects_external=False
            for i in matched:
                issue=deletion_issue({**job,'state':state},i)
                h=i.get('head') or i.get('basis') or {}
                task={'id':id,'key':i['key'],'sequence':job['sequence'],'order':h.get('number') or i['key'],
                      'name':h.get('name') or h.get('store'),'warehouse':h.get('warehouse'),
                      'action':issue[0] if issue else '可随订单清理','reason':issue[1] if issue else '任务已停止；仅清理所选订单的关联记录',
                      'can_end':can_end_local(job,i),'oid':h.get('oid')}
                tasks.append(task)
                # Platform state is informational, never a deletion veto.
                key=(h.get('oid'),h.get('warehouse'))
                if pairs is None or key in pairs:
                    result=i.get('result') or {}
                    submitted=bool(i.get('order_id') or result.get('binding') or original_pending(i))
                    if submitted and all(key):
                        executed.add(key)
                    if i.get('package') or i.get('purchase_id') or submitted:
                        affects_external=True
            if affects_external:external.append(id+' 含原平台采购身份；本地删除不会撤销平台采购')
            ax.append([id,raw]);evidence.append(['ax',id,state,raw])
        for id,raw in db.execute('SELECT id,payload FROM ax.ax_schedules ORDER BY rowid'):
            if wr.loads(raw).get('basis',{}).get('oid') in oids:evidence.append(['ax_schedule',id,raw])
    return {'parents':parents,'docs':sorted(related_docs),'external':external,'executed':sorted(executed),
            'ax':ax,'token':digest(parents),'blockers':blockers,'tasks':tasks}

ATTACHMENTS = (
    ('ax','aoxiang/workflows.sqlite3','翱象批次库'),
    ('cache0','archive_index.sqlite3','订单归档索引库'),
    ('cache1','lifecycle_index.sqlite3','生命周期索引库'),
    ('cache2','payment_matching/index-v1.sqlite3','付款匹配索引库'),
)


def connect(path):
    from sqlite_identity import canonical
    from workbench_writer import connect as writer
    db=writer(path,timeout=.2)
    try:
        db.execute('PRAGMA secure_delete=ON')
        for name,relative,label in ATTACHMENTS:
            file=Path(path).parent/relative
            if file.exists():
                try:
                    uri=canonical(file,create=False).as_uri()+'?mode=rw'
                    db.execute(f'ATTACH DATABASE ? AS {name}',(uri,))
                except (OSError,sqlite3.DatabaseError) as exc:
                    raise wr.Conflict(f'{label}无法打开：{exc}') from exc
        return db
    except BaseException:
        db.close()
        raise

def require_atomic_journals(db,*,configure=True):
    """ATTACH crash atomicity requires disk main + rollback journals, not WAL."""
    from work_repository import Conflict
    modes={}
    for _,name,file in db.execute('PRAGMA database_list'):
        if name=='temp':continue
        mode=db.execute(f'PRAGMA {name}.journal_mode').fetchone()[0].lower();modes[name]=mode
        if not file or mode not in {'delete','truncate','persist'}:
            raise Conflict('尚未删除：跨库原子删除要求磁盘回滚日志；当前 '+name+'='+mode+'。请先在数据库维护中核对日志模式，不能在WAL下承诺断电原子性')
    if configure:
        for name in modes:
            db.execute(f'PRAGMA {name}.synchronous=FULL');db.execute(f'PRAGMA {name}.secure_delete=ON')
    return modes

def begin_delete(db, progress, cancel):
    from sqlite_write import begin
    from workbench_writer import activate

    # Writer activates the main database when BEGIN IMMEDIATE acquires its lock.
    begin(db,cancel,on_wait=lambda _:progress('等待其他操作释放数据库（可取消）…'))
    try:
        modes=require_atomic_journals(db,configure=False)
        for name,_,label in ATTACHMENTS:
            if name not in modes:
                continue
            try:
                checked=activate(db,workflow=name=='ax',schema=name)
                if name=='ax' and not checked:
                    raise wr.Conflict('缺少翱象批次资料格式')
            except (sqlite3.DatabaseError,wr.Conflict) as exc:
                raise wr.Conflict(f'{label}写入格式不兼容：{exc}') from exc
        return modes
    except BaseException:
        db.rollback()
        raise


def preflight(db, progress, cancel):
    progress('检查主库和挂载库写入兼容性…')
    require_atomic_journals(db)
    try:
        begin_delete(db,progress,cancel)
    finally:
        db.rollback()


def commit_delete(db, operations, progress):
    progress(CommitProgress(True,deleting=True))
    try:
        db.commit()
    except Exception as exc:
        state='unknown'
        try:
            if db.in_transaction:
                db.rollback()
                state='not_started'
            else:
                found=(sum(db.execute('SELECT 1 FROM deletion_component_outbox WHERE operation_id=?',
                                      (operation,)).fetchone() is not None for operation in operations)
                       if 'deletion_component_outbox' in tables(db) else 0)
                if found==len(operations):
                    state='committed'
                elif not found:
                    state='not_started'
        except sqlite3.Error:
            pass
        if state!='committed':
            exc.deletion_commit_state=state
            raise
    progress(CommitProgress(False,deleting=True))


def prune_purchases(db,docs,oids,cancel,scopes=None):
    import purchases
    for did in docs:
        retained=[];survives=False
        for version,old_digest,raw in db.execute('SELECT version,digest,payload FROM purchase_versions WHERE docid=? ORDER BY version',(did,)):
            checkpoint(cancel);p=wr.loads(raw)
            if purchases.fingerprint(p)!=old_digest:raise ValueError('采购快照校验失败，未删除')
            for row in p['rows']:
                row['links']=[l for l in row.get('links',[]) if not selected_head(l['head'],oids,scopes)]
                survives=survives or bool(row['links'])
            retained.append((version,purchases.fingerprint(p),wr.dumps(p),p))
        if not survives:
            for t in ('purchase_link_index','purchase_events','purchase_versions','purchase_documents'):db.execute(f'DELETE FROM {t} WHERE docid=?',(did,))
            continue
        for version,h,raw,_ in retained:db.execute('UPDATE purchase_versions SET digest=?,payload=? WHERE docid=? AND version=?',(h,raw,did,version))
        cur=db.execute('SELECT current FROM purchase_documents WHERE docid=?',(did,)).fetchone()[0]
        current=next(p for version,_,_,p in retained if version==cur)
        db.execute('DELETE FROM purchase_link_index WHERE docid=?',(did,))
        for row in current['rows']:
            for link in row['links']:
                h=link['head'];db.execute('INSERT INTO purchase_link_index VALUES(?,?,?,?,?,?,?)',(did,row['line_id'],h['oid'],h['revision'],h['warehouse'],row['sku'],link['quantity']))

def scrub_workflow_events(db,id,gone,*,scoped=False):
    identities={i.get('item_id') for i in gone if i.get('item_id')}
    fields=('number',) if scoped else ('oid','number','name','store')
    terms={v for i in gone for v in [i.get('key'),*((i.get('head') or i.get('basis') or {}).get(k) for k in fields)] if isinstance(v,str) and v}
    for sequence,raw in db.execute('SELECT sequence,payload FROM ax.ax_workflow_events WHERE id=?',(id,)).fetchall():
        e=wr.loads(raw)
        if e.get('item_id') in identities:db.execute('DELETE FROM ax.ax_workflow_events WHERE id=? AND sequence=?',(id,sequence))
        elif (not scoped or not e.get('item_id')) and any(t in str(e.get('message','')) for t in terms):
            e['message']='已清理所选订单内容；保留共享批次技术事件'
            db.execute('UPDATE ax.ax_workflow_events SET payload=? WHERE id=? AND sequence=?',(wr.dumps(e),id,sequence))

def prepare(path,heads,progress=lambda _:None,cancel=None,*,inspect=False,recover_pending=False,pending_details=False):
    oids=list(dict.fromkeys(h['oid'] for h in heads))
    if not oids:raise ValueError('请勾选要彻底删除的订单')
    with closing(connect(path)) as db:
        preflight(db,progress,cancel)
        progress('读取订单与关联数据，核对删除范围…')
        db.execute('BEGIN');chunks.require_current(db,cancel)
        scoped=all(h.get('warehouse') in (*archive.WAREHOUSES,archive.LEGACY) for h in heads)
        if inspect:
            from jst_auto_order_store import pending_deletion_orders, require_resolved_deletion
            scopes=[(h['oid'],h['warehouse']) for h in heads] if scoped else [(oid,None) for oid in oids]
            if recover_pending:
                pending=pending_deletion_orders(db,scopes,cancel)
                if pending:
                    if scoped:
                        _scoped_heads(db,heads,oids,with_names=False)
                    else:
                        for h in heads:
                            revision=db.execute('SELECT o.current,r.digest FROM normal_orders o JOIN normal_revisions r '
                                                'ON r.oid=o.oid AND r.revision=o.current WHERE o.oid=?',(h['oid'],)).fetchone()
                            if revision!=(h['revision'],h['digest']):raise wr.Conflict('原签发已变化，请刷新再删除')
                    result={'pending_jst_orders':{task['online']:task['sequence'] for task in pending}}
                    if pending_details:result['pending_jst_details']=pending
                    return result
            else:
                require_resolved_deletion(db,scopes,cancel)
        if scoped:
            return scoped_snapshot(db,heads,cancel,progress,inspect)
        plan=snapshot(db,oids,cancel,progress,inspect=inspect)
        for h in heads:
            p=next(p for p in plan['parents'] if p['oid']==h['oid'])
            if h['revision']!=p['revision'] or h['digest']!=p['digest']:raise wr.Conflict('原签发已变化，请刷新再删除')
        plan['oids']=oids
    return plan

def inspect_deletion(path,heads,progress=lambda _:None,cancel=None,*,recover_pending=False,pending_details=False):
    return prepare(path,heads,progress,cancel,inspect=True,recover_pending=recover_pending,
                   pending_details=pending_details)


def selected_head(head,oids,scopes=None):
    if head.get('oid') not in oids:return False
    return scopes is None or (head.get('oid'),head.get('warehouse')) in scopes


def _scoped_heads(db,heads,oids,*,with_names=True):
    import warehouse_execution as execution
    selected=[]
    current=execution.heads(db,[{'oid':oid} for oid in oids],with_names=with_names)
    for supplied in heads:
        choices=[h for h in current if h['oid']==supplied['oid'] and h['warehouse']==supplied['warehouse']]
        if len(choices)!=1:raise wr.Conflict('所选仓单已删除或本轮未参与，请刷新删除范围')
        h=choices[0]
        if any(h[k]!=supplied[k] for k in ('revision','digest')):raise wr.Conflict('所选仓签发已变化，请刷新删除范围')
        selected.append(h)
    if len({(h['oid'],h['warehouse']) for h in selected})!=len(selected):raise ValueError('不能重复选择同一仓单')
    return current,selected


def scoped_snapshot(db,heads,cancel=None,progress=lambda _:None,inspect=False):
    oids=list(dict.fromkeys(h['oid'] for h in heads))
    current,selected=_scoped_heads(db,heads,oids)
    plan=snapshot(db,oids,cancel,progress,inspect=inspect,selected=selected)
    pairs={(h['oid'],h['warehouse']) for h in selected};full=[]
    for p in plan['parents']:
        active={h['warehouse'] for h in current if h['oid']==p['oid']}
        chosen={w for oid,w in pairs if oid==p['oid']}
        p['all_warehouses']=sorted(active);p['remaining_warehouses']=sorted(active-chosen);p['warehouses']=sorted(chosen)
        if active<=chosen:full.append(p['oid'])
    # A warehouse child's frozen pointer, not the parent's latest calculation,
    # defines the approved scope. Progress in another warehouse is harmless.
    plan.update(oids=oids,scopes=selected,full_oids=full,
                token=digest([{k:h.get(k) for k in ('oid','warehouse','revision','digest','execution_epoch')} for h in selected]))
    plan['tasks']=[t for t in plan['tasks'] if (t['oid'],t['warehouse']) in pairs]
    return plan


def _row_summary(editor,node):
    # Only one store's surviving rows are decoded, never a whole workday or all
    # historical revisions together. The canonical business summarizer is reused.
    import result_semantics
    return result_semantics.summarize(editor.value(node))


def _keep_audit(entry,name,removed,warehouses):
    if name=='must_list_audit' and entry.get('warehouse'):
        return entry['warehouse'] not in warehouses
    return entry.get('sku') not in removed


def _prune_result(editor,tree,path,warehouses):
    removed=set()
    def keep(row):
        if archive.warehouse(row) in warehouses:removed.add(row['E']);return False
        return True
    tree=editor.update(tree,(*path,'rows'),lambda n:editor.filter(n,keep))
    row_node=editor.get(tree,(*path,'rows'),None)
    if row_node is not None:
        import result_semantics
        tree=editor.update(tree,(*path,'summary'),lambda n:editor.encode(result_semantics.summarize(row_node)))
    # Do not retain deleted business quantities in SKU-specific annotations.
    for name in ('must_list_audit','allocation_audit'):
        tree=editor.update(tree,(*path,name),lambda n:editor.filter(n,lambda v:_keep_audit(v,name,removed,warehouses)))
    listing=editor.get(tree,(*path,'must_list')) or {}
    if listing.get('source')==CATALOG_SOURCE:
        audit=editor.get(tree,(*path,'must_list_audit'),[])
        scoped=scope_catalog_summary(listing,listing['warehouses'].keys()-warehouses,row_node or [],audit)
        tree=editor.update(tree,(*path,'must_list'),lambda _:editor.encode(scoped))
    tree=editor.update(tree,(*path,'new_products','selection'),lambda n:editor.drop_keys(n,removed))
    tree=editor.update(tree,(*path,'monthly_first_fill','skipped'),lambda n:editor.drop_keys(n,removed))
    selection=editor.get(tree,(*path,'new_products','selection'),{})
    tree=editor.update(tree,(*path,'monthly_first_fill','selected'),lambda n:editor.encode(len(selection)))
    tree=editor.update(tree,(*path,'preissue','edits'),lambda n:editor.drop_keys(n,removed))
    edits=editor.get(tree,(*path,'preissue','edits'),{})
    refs={v.get('list_revision') for v in edits.values()}
    def listings(node):
        if node[0]=='dict':return ['dict',[[k,v] for k,v in node[1] if k in refs]]
        return editor.encode({k:v for k,v in editor.value(node).items() if k in refs})
    tree=editor.update(tree,(*path,'preissue','lists'),listings)
    tree=editor.update(tree,(*path,'preissue','risks'),lambda n:editor.filter(n,lambda r:r.get('sku') not in removed and r.get('warehouse') not in warehouses))
    ids={r['id'] for r in editor.get(tree,(*path,'preissue','risks'),[])}
    tree=editor.update(tree,(*path,'preissue','confirmed'),lambda n:editor.filter(n,lambda x:x in ids))
    return tree,removed


def prepare_scoped_rewrites(db,plan,scratch,progress,cancel):
    """Stage child-specific source and shared-draft projections without writes."""
    editor=storage.Editor(db,scratch,progress,cancel);prepared=[];records=[]
    by_day={};by_oid={}
    for head in plan['scopes']:
        by_day.setdefault(head['day'],{}).setdefault(head['store'],set()).add(head['warehouse'])
        by_oid.setdefault(head['oid'],set()).add(head['warehouse'])
    for oid,warehouses in by_oid.items():
        if oid in plan['full_oids']:continue
        for rev, in db.execute('SELECT revision FROM normal_revisions WHERE oid=? ORDER BY revision',(oid,)):
            records.append(('normal_revisions',(oid,rev),warehouses))
    for day,stores in by_day.items():
        full_codes={p['store'] for p in plan['parents'] if p['day']==day and p['oid'] in plan['full_oids']}
        for rev, in db.execute('SELECT revision FROM normal_work_revisions WHERE day=?',(day,)):
            records.append(('normal_work_revisions',rev,(stores,full_codes)))
        if db.execute('SELECT 1 FROM jobs WHERE day=?',(day,)).fetchone():records.append(('jobs',day,(stores,full_codes)))
        if {'scheduled_runs','scheduled_values'}<=tables(db):
            for store,warehouses in stores.items():
                for rid,name in db.execute('SELECT v.run_id,v.name FROM scheduled_values v JOIN scheduled_runs r ON r.id=v.run_id WHERE r.day=? AND v.name=?',(day,'result:'+store)):
                    records.append(('scheduled_values',(rid,name),warehouses))
    for i,(table,key,scope) in enumerate(records,1):
        where='oid=? AND revision=?' if table=='normal_revisions' else 'revision=?' if table=='normal_work_revisions' else 'run_id=? AND name=?' if table=='scheduled_values' else 'day=?'
        args=key if isinstance(key,tuple) else (key,)
        row=db.execute(f'SELECT payload'+(',digest' if table!='normal_work_revisions' else '')+f' FROM {table} WHERE {where}',args).fetchone()
        if row is None:raise wr.Conflict('分仓快照在准备时变化，请重新核对删除范围')
        blob=row[0];expected=row[1] if table!='normal_work_revisions' else None
        checkpoint(cancel);manifest=chunks.require_manifest(blob);original=manifest['tree']
        if editor.checksum(original)!=(manifest['digest'],manifest['size']):raise ValueError('完整快照校验失败，未删除')
        if expected and (manifest.get('binding') or manifest['digest'])!=expected:raise ValueError('快照与索引不一致，未删除')
        tree=original;info={'original_digest':manifest['digest']}
        if table=='normal_revisions':
            tree,removed=_prune_result(editor,tree,('result',),scope)
            tree=editor.update(tree,('item_ids',),lambda n:editor.drop_keys(n,removed))
            result=editor.get(tree,('result',));profile=editor.get(tree,('new_focus',))
            binding=orders.fingerprint_owned(result,profile)
        elif table=='scheduled_values':
            tree,_=_prune_result(editor,tree,(),scope);binding=None
        else:
            stores,full_codes=scope
            if stores or full_codes:
                tree=editor.drop_keys(tree,{'store_input_checks'})
            if full_codes:
                pack=editor.rewrite(blob,full_codes,expected if table=='jobs' else None);tree=pack.tree
            for store,warehouses in stores.items():
                if store in full_codes:continue
                tree,removed=_prune_result(editor,tree,('results',store),warehouses)
                for field in ('store_recalculations', 'store_recalc_prior', 'updated_store_inputs','reviewed_store_results'):
                    tree=editor.update(tree,(field,),lambda n:editor.drop_keys(n,{store}))
                for field in ('overrides','new_product_bases'):
                    tree=editor.update(tree,(field,store),lambda n:editor.drop_keys(n,removed))
                tree=editor.update(tree,('preissue_drafts',store,'edits'),lambda n:editor.drop_keys(n,removed))
                draft_edits=editor.get(tree,('preissue_drafts',store,'edits'),{})
                refs={v.get('list_revision') for v in draft_edits.values()}
                tree=editor.update(tree,('preissue_drafts',store,'lists'),lambda n:editor.encode({k:v for k,v in editor.value(n).items() if k in refs}))
                tree=editor.update(tree,('execution_warehouses',store),lambda n:editor.filter(n,lambda w:w not in warehouses))
            tree=editor.update(tree,('pending_copy',),lambda n:editor.block(None),create=True)
            binding=None
            if table=='jobs':info=editor.job_summary(tree)
        sha,size=editor.checksum(tree);pack=chunks.Prepared(tree,sha,size,{},binding=binding)
        prepared.append((table,key,hashlib.sha256(blob).digest(),pack,info))
        del blob,row
        progress(RowProgress('准备分仓业务明细清理',i,len(records)))
    prepare_verified_references(db,scratch,progress,cancel)
    scratch.commit();return prepared


def prepare_verified_references(db,scratch,progress,cancel):
    """Keep operation-local verified receipts on disk, never source blob lists."""
    cache_source=db if 'maintenance_chunk_refs' in tables(db) else None
    scratch.execute('CREATE TABLE verified_chunks(hash TEXT PRIMARY KEY,refs TEXT NOT NULL)')
    if 'snapshot_chunks' in tables(db):
        total=db.execute('SELECT COUNT(*) FROM snapshot_chunks').fetchone()[0]
        for i,(h,size,data) in enumerate(db.execute('SELECT hash,size,data FROM snapshot_chunks'),1):
            refs=storage.references_for(scratch,h,size,data,cancel,cache_source=cache_source)
            scratch.execute('INSERT INTO verified_chunks VALUES(?,?)',(h,wr.dumps(refs)))
            if i%32==0 or i==total:progress(RowProgress('准备共享附件引用（首次需核对历史块）',i,total))
    for table in ('normal_revisions','warehouse_execution_revisions','normal_work_revisions','jobs'):
        if table not in tables(db):continue
        for blob, in db.execute(f'SELECT payload FROM {table}'):
            checkpoint(cancel);chunks.require_manifest(blob)


def apply_scoped_rewrites(db,scratch,prepared,progress,cancel):
    for table,key,old,pack,info in prepared:
        where='oid=? AND revision=?' if table=='normal_revisions' else 'revision=?' if table=='normal_work_revisions' else 'run_id=? AND name=?' if table=='scheduled_values' else 'day=?'
        args=key if isinstance(key,tuple) else (key,)
        row=db.execute(f'SELECT payload FROM {table} WHERE {where}',args).fetchone()
        if not row or hashlib.sha256(row[0]).digest()!=old:raise wr.Conflict('共享计算或草稿在核对后变化，请重新核对删除范围')
    for h,size,raw in scratch.execute('SELECT hash,size,data FROM snapshot_chunks'):
        checkpoint(cancel);db.execute('INSERT OR IGNORE INTO snapshot_chunks VALUES(?,?,?)',(h,size,raw))
    for table,key,old,pack,info in prepared:
        checkpoint(cancel);blob=chunks.put(db,pack,cancel=cancel)
        if table=='normal_revisions':db.execute('UPDATE normal_revisions SET digest=?,payload=? WHERE oid=? AND revision=?',(pack.binding,blob,*key))
        elif table=='normal_work_revisions':db.execute('UPDATE normal_work_revisions SET payload=? WHERE revision=?',(blob,key))
        elif table=='scheduled_values':db.execute('UPDATE scheduled_values SET digest=?,payload=? WHERE run_id=? AND name=?',(pack.digest,blob,*key))
        elif not info['stores']:db.execute('DELETE FROM jobs WHERE day=?',(key,))
        else:db.execute('UPDATE jobs SET revision=?,digest=?,saved=?,summary=?,payload=? WHERE day=?',(uuid.uuid4().hex,pack.digest,wr.now(),wr.dumps(info),blob,key))
    storage.publish_cache(db,scratch)


def _prune_legacy_feedback(db,oid,selected,progress,cancel):
    if 'merchant_feedback' not in tables(db):return
    for revision,version,raw in db.execute('SELECT revision,version,payload FROM merchant_feedback WHERE oid=?',(oid,)).fetchall():
        checkpoint(cancel);value=wr.loads(raw);incoming=value.get('incoming',{})
        source=db.execute('SELECT payload FROM normal_revisions WHERE oid=? AND revision=?',(oid,revision)).fetchone()
        rows=chunks.load(source[0],db,paths=[('result','rows')]).get(('result','rows'),[]) if source else []
        products={r['E']:r for r in rows}
        removed={r['E'] for r in rows if archive.warehouse(r) in selected}|{sku for sku,item in incoming.items() if item.get('warehouse') in selected}
        if not removed:continue
        for field in ('values','incoming'):
            value[field]={sku:item for sku,item in value.get(field,{}).items() if sku not in removed}
        value['pending']=[sku for sku in value.get('pending',[]) if sku not in removed]
        value['unpriced']=[sku for sku in value.get('unpriced',[]) if sku not in removed]
        value['warehouses']={w:v for w,v in value.get('warehouses',{}).items() if w not in selected}
        if not value.get('values') and not value.get('incoming'):
            db.execute('DELETE FROM merchant_feedback WHERE oid=? AND revision=? AND version=?',(oid,revision,version));continue
        import result_semantics as sem
        value['unpriced']=[sku for sku in value['values'] if not sem.numeric(products.get(sku,{}).get('V'))]
        value['estimated_amount']=round(sum(qty*products[sku]['V'] for sku,qty in value['values'].items() if sku not in value['unpriced']),2)
        value['status']='部分确认' if value.get('pending') else '已确认'
        sources={s['sha'] for item in value['incoming'].values() for s in item.get('sources',[]) if s.get('sha')}
        value['files']=[f for f in value.get('files',[]) if f.get('sha') in sources]
        db.execute('UPDATE merchant_feedback SET payload=? WHERE oid=? AND revision=? AND version=?',(wr.dumps(value),oid,revision,version))

def strip_work(value,codes,*,owned=False,progress=lambda _:None,cancel=None):
    checkpoint(cancel)
    p=dict(value) if owned else copy.deepcopy(value)
    if codes:
        p.pop('store_input_checks',None)
    for k in ('deletion_generations','warehouse_deletion_generations','execution_warehouses','states','results','store_presets','store_ui','overrides','default_by_store','preissue_drafts','new_product_bases','_calculation_settings','store_recalculations','store_recalc_prior','updated_store_inputs','reviewed_store_results'):
        if isinstance(p.get(k),dict):p[k]={s:v for s,v in p[k].items() if s not in codes}
    from scheduled_snapshots import Results, subset
    if isinstance(p.get('results'), Results):
        p['results'] = subset(p['results'], [s for s in p['results'] if s not in codes])
    loaded=p.get('loaded')
    if loaded and owned:
        loaded=dict(loaded);p['loaded']=loaded
        if loaded.get('warehouse_rows') is not None:loaded['warehouse_rows']=dict(loaded['warehouse_rows'])
        if loaded.get('intake'):loaded['intake']=dict(loaded['intake'])
    if loaded:
        for k in ('stores','blocked'):
            if k in loaded:loaded[k]={s:v for s,v in loaded[k].items() if s not in codes}
        loaded['normalized']=[r for r in loaded.get('normalized',[]) if r[0].get('B') not in codes]
        for w,rows in loaded.get('warehouse_rows',{}).items():loaded['warehouse_rows'][w]=[r for r in rows if r[0].get('B') not in codes]
        data=loaded.get('intake') or {}
        data['stores']={s:v for s,v in data.get('stores',{}).items() if s not in codes}
        data['conflicts']=[c for c in data.get('conflicts',[]) if c['store'] not in codes]
        import engine
        field=(loaded.get('config') or engine.config())['sales_fields']['store_code']
        data['selected']=[r for r in data.get('selected',[]) if engine.adapter.identifier(r.get('values',{}).get(field))[0] not in codes]
    # Export logs can contain several stores and original paths: remove only affected entries.
    def affected(e):
        if isinstance(e,dict):return e.get('store') in codes or any(affected(v) for v in e.values())
        if isinstance(e,list):return any(affected(v) for v in e)
        return False
    p['export_log']=[e for e in p.get('export_log',[]) if not affected(e)]
    p['pending_copy']=None
    checkpoint(cancel)
    return p

def strip_current(value,codes,progress=lambda _:None,cancel=None):
    progress('仅移除受影响门店，保留其他门店参数与结果…')
    return strip_work(value,codes,owned=True,progress=progress,cancel=cancel)


def strip_current_warehouses(value,scopes,progress=lambda _:None,cancel=None):
    """Remove executed business rows, keep shared raw inputs and sibling rules."""
    import result_semantics
    p=dict(value);p['results']=dict(value.get('results') or {})
    by_store={}
    for h in scopes:by_store.setdefault(h['store'],set()).add(h['warehouse'])
    for store,warehouses in by_store.items():
        checkpoint(cancel);result=p['results'].get(store)
        if not result:continue
        removed={r['E'] for r in result['rows'] if archive.warehouse(r) in warehouses}
        rows=[r for r in result['rows'] if archive.warehouse(r) not in warehouses]
        p['results'][store]={**result,'rows':rows,'summary':result_semantics.summarize(rows)}
        projected=p['results'][store]
        for name in ('must_list_audit','allocation_audit'):
            if name in result:projected[name]=[v for v in result[name] if _keep_audit(v,name,removed,warehouses)]
        listing=projected.get('must_list') or {}
        if listing.get('source')==CATALOG_SOURCE:
            projected['must_list']=scope_catalog_summary(listing,listing['warehouses'].keys()-warehouses,rows,projected['must_list_audit'])
        if result.get('new_products'):
            projected['new_products']={**result['new_products'],'selection':{k:v for k,v in result['new_products'].get('selection',{}).items() if k not in removed}}
        if result.get('monthly_first_fill'):
            audit=result['monthly_first_fill'];projected['monthly_first_fill']={**audit,'skipped':{k:v for k,v in audit.get('skipped',{}).items() if k not in removed}}
            if 'selected' in audit:projected['monthly_first_fill']['selected']=len(projected.get('new_products',{}).get('selection',{}))
        if result.get('preissue'):
            state=result['preissue'];edits={k:v for k,v in state.get('edits',{}).items() if k not in removed};refs={v.get('list_revision') for v in edits.values()}
            risks=[r for r in state.get('risks',[]) if r.get('sku') not in removed and r.get('warehouse') not in warehouses];ids={r['id'] for r in risks}
            projected['preissue']={**state,'edits':edits,'lists':{k:v for k,v in state.get('lists',{}).items() if k in refs},'risks':risks,'confirmed':[v for v in state.get('confirmed',[]) if v in ids]}
        for field in ('overrides','new_product_bases'):
            mapping=p.get(field)
            if isinstance(mapping,dict) and isinstance(mapping.get(store),dict):p[field]={**mapping,store:{k:v for k,v in mapping[store].items() if k not in removed}}
        mapping=p.get('preissue_drafts')
        if isinstance(mapping,dict) and store in mapping:
            draft=dict(mapping[store]);p['preissue_drafts']={**mapping,store:draft}
            if isinstance(draft.get('edits'),dict):draft['edits']={k:v for k,v in draft['edits'].items() if k not in removed}
            refs={v.get('list_revision') for v in draft.get('edits',{}).values()}
            if isinstance(draft.get('lists'),dict):draft['lists']={k:v for k,v in draft['lists'].items() if k in refs}
        selected=p.get('execution_warehouses')
        if isinstance(selected,dict) and store in selected:p['execution_warehouses']={**selected,store:[w for w in selected[store] if w not in warehouses]}
    p['pending_copy']=None;progress('所选仓业务明细已清理；另一仓计算和供货配置保留。')
    return p

def references(node):
    if node[0]=='ref':yield node[1]
    elif node[0]=='dict':
        for _,child in node[1]:yield from references(child)
    elif node[0] in ('array','map'):
        for child in node[1]:yield from references(child)

def collect_shared(db,folder,cancel=None,progress=lambda _:None,*,verified=None):
    """Reclaim unreferenced blocks and files; validate every live manifest first."""
    chunks.require_current(db,cancel)
    live=set();work_ids=set();hashes=set();available=tables(db);storage.cache_schema(db)
    progress('核对存活订单及共享资料引用…')
    if 'normal_revisions' in available:
        for raw, in db.execute('SELECT payload FROM normal_revisions'):
            checkpoint(cancel)
            revision=chunks.load(raw,db,paths=[('work_revision',)],progress=lambda s:checkpoint(cancel)).get(('work_revision',))
            if revision:work_ids.add(revision)
    for rev, in db.execute('SELECT revision FROM normal_work_revisions').fetchall():
        if rev not in work_ids:db.execute('DELETE FROM normal_work_revisions WHERE revision=?',(rev,))
    for table in ('normal_revisions','warehouse_execution_revisions','normal_work_revisions','jobs','scheduled_values','manual_values'):
        if table not in available:continue
        for raw, in db.execute(f'SELECT payload FROM {table}'):
            checkpoint(cancel);m=chunks.require_manifest(raw)
            live.update(references(m['tree']))
    if 'snapshot_chunks' in available:
        for h, in db.execute('SELECT hash FROM snapshot_chunks').fetchall():
            checkpoint(cancel)
            if h not in live:db.execute('DELETE FROM snapshot_chunks WHERE hash=?',(h,))
    # Shared raw imports may also be used by saved catalogs, presets, and other stores.
    # Reclaim lifecycle attachments only after all surviving documents are inspected.
    for table in ('lifecycle_versions','purchase_versions','merchant_feedback'):
        if table in available:
            for raw, in db.execute(f'SELECT payload FROM {table}'):hashes.update(storage.hashes(raw,cancel))
    if 'lifecycle_events' in available:
        for raw, in db.execute("SELECT detail FROM lifecycle_events WHERE action='业务未变化，留存新原件' AND detail IS NOT NULL"):hashes.update(storage.hashes(raw,cancel))
    if 'snapshot_chunks' in available:
        storage.cache_schema(db);total=db.execute('SELECT COUNT(*) FROM snapshot_chunks').fetchone()[0]
        for i,(h,) in enumerate(db.execute('SELECT hash FROM snapshot_chunks'),1):
            checkpoint(cancel)
            cached=verified.execute('SELECT refs FROM verified_chunks WHERE hash=?',(h,)).fetchone() if verified is not None else None
            if cached is not None:hashes.update(wr.loads(cached[0]))
            else:
                size,raw=db.execute('SELECT size,data FROM snapshot_chunks WHERE hash=?',(h,)).fetchone()
                hashes.update(storage.references_for(db,h,size,raw,cancel));del raw
            if i%32==0 or i==total:progress(RowProgress('核对共享附件引用',i,total))
        db.execute('DELETE FROM maintenance_chunk_refs WHERE hash NOT IN (SELECT hash FROM snapshot_chunks)')
    for table in ('jst_baselines','jst_generations','stocking_lists'):
        if table in available:
            col='data' if table=='stocking_lists' else 'payload'
            for raw, in db.execute(f'SELECT {col} FROM {table}'):hashes.update(storage.hashes(raw,cancel))
    # Maintained catalogs/lists (including explicit version history) are live owners.
    for name in ('warehouse_catalogs','must_sell.json','new_product_focus.json'):
        p=Path(folder)/name
        for f in p.rglob('*.json') if p.is_dir() else ([p] if p.exists() else []):
            checkpoint(cancel);hashes.update(storage.hashes(f.read_bytes(),cancel))
    for table in ('lifecycle_files','purchase_files','source_files','jst_files'):
        if table in available:
            for sha, in db.execute(f'SELECT sha FROM {table}').fetchall():
                checkpoint(cancel)
                if sha not in hashes:db.execute(f'DELETE FROM {table} WHERE sha=?',(sha,))
    checkpoint(cancel)


def prepare_rewrites(db,plan,scratch,progress,cancel):
    """Prepare outside the writer lock. Recheck exact source blobs before use."""
    chunks.require_current(db,cancel)
    editor=storage.Editor(db,scratch,progress,cancel);prepared=[]
    records=[]
    for day in dict.fromkeys(h['day'] for h in plan['parents']):
        codes={h['store'] for h in plan['parents'] if h['day']==day}
        for rev, in db.execute('SELECT revision FROM normal_work_revisions WHERE day=?',(day,)):
            records.append(('normal_work_revisions',rev,day,codes))
        for _, in db.execute('SELECT day FROM jobs WHERE day=?',(day,)):
            records.append(('jobs',day,day,codes))
    rewritten={}
    for i,(table,key,day,codes) in enumerate(records,1):
        col='day' if table=='jobs' else 'revision'
        row=db.execute(f'SELECT payload'+(',digest' if table=='jobs' else '')+f' FROM {table} WHERE {col}=?',(key,)).fetchone()
        if row is None:raise wr.Conflict('当天共享作业在准备时变化，请重新核对删除范围')
        blob=row[0];expected=row[1] if table=='jobs' else None
        checkpoint(cancel);progress(RowProgress('准备当天作业清理',i-1,len(records)))
        source_hash=hashlib.sha256(blob).digest()
        # The current draft and signed work revisions can hold identical bytes.
        # Reuse only within the same day (hence the same selected stores).
        if (day,source_hash) not in rewritten:
            pack=editor.rewrite(blob,codes,expected)
            rewritten[day,source_hash]=pack,editor.original_digest
        pack,original_digest=rewritten[day,source_hash]
        if expected and expected!=original_digest:raise ValueError('作业快照与索引不一致')
        info={'original_digest':original_digest}
        if table=='jobs':
            states=editor.get(pack.tree,('states',),{})
            if states:
                from datetime import date
                if date.fromisoformat(day).isoformat()!=day:raise ValueError('日期须为YYYY-MM-DD')
                if editor.get(pack.tree,('schema',))!=1 or editor.get(pack.tree,('day',))!=day:raise ValueError('作业快照与日期不一致')
                info=editor.job_summary(pack.tree)
            else:info={'stores':{}}
        prepared.append((table,key,source_hash,pack,info))
        del blob,row
        progress(RowProgress('准备当天作业清理',i,len(records)))
    # Read existing receipts in place; stage only changed receipts. Every source
    # block is still verified, and no source cache writes precede the write lock.
    cache_source=db if 'maintenance_chunk_refs' in tables(db) else None
    scratch.execute('CREATE TABLE verified_chunks(hash TEXT PRIMARY KEY,refs TEXT NOT NULL)')
    if 'snapshot_chunks' in tables(db):
        total=db.execute('SELECT COUNT(*) FROM snapshot_chunks').fetchone()[0]
        for i,(h,size,data) in enumerate(db.execute('SELECT hash,size,data FROM snapshot_chunks'),1):
            refs=storage.references_for(scratch,h,size,data,cancel,cache_source=cache_source)
            scratch.execute('INSERT INTO verified_chunks VALUES(?,?)',(h,wr.dumps(refs)))
            if i%32==0 or i==total:progress(RowProgress('准备共享附件引用（首次需核对历史块）',i,total))
    # The former compatibility pass also validated every current manifest,
    # including orphan work and old revisions about to be removed. Retain that
    # integrity boundary independently of retired-format support.
    for table in ('normal_revisions','normal_work_revisions','jobs'):
        for blob, in db.execute(f'SELECT payload FROM {table}'):
            checkpoint(cancel);chunks.require_manifest(blob)
    scratch.commit();return prepared


def apply_rewrites(db,scratch,prepared,days,progress,cancel):
    chunks.schema(db)
    expected={(table,key):old for table,key,old,_,_ in prepared};current={}
    for day in days:
        current.update({('normal_work_revisions',rev):hashlib.sha256(blob).digest() for rev,blob in db.execute('SELECT revision,payload FROM normal_work_revisions WHERE day=?',(day,))})
        current.update({('jobs',day):hashlib.sha256(blob).digest() for blob, in db.execute('SELECT payload FROM jobs WHERE day=?',(day,))})
    if current!=expected:raise wr.Conflict('当天共享作业在准备后变化，请重新核对删除范围')
    # This exact set/content check already runs under BEGIN IMMEDIATE. There is
    # no intervening source mutation: do not read every payload a second time.
    for h,size,raw in scratch.execute('SELECT hash,size,data FROM snapshot_chunks'):
        checkpoint(cancel);db.execute('INSERT OR IGNORE INTO snapshot_chunks VALUES(?,?,?)',(h,size,raw))
    for table,key,old,pack,info in prepared:
        checkpoint(cancel)
        if table=='jobs':
            if not info['stores']:db.execute('DELETE FROM jobs WHERE day=?',(key,))
            else:db.execute('UPDATE jobs SET revision=?,digest=?,saved=?,summary=?,payload=? WHERE day=?',(uuid.uuid4().hex,pack.digest,wr.now(),wr.dumps(info),chunks.put(db,pack,cancel=cancel),key))
        else:
            # Preserve unchanged records byte-for-byte.
            if pack.digest!=info['original_digest']:db.execute('UPDATE normal_work_revisions SET payload=? WHERE revision=?',(chunks.put(db,pack,cancel=cancel),key))
    storage.publish_cache(db,scratch)
    progress('当天作业清理已写入事务，继续核对共享引用…')


def clear_indexes(db,oids,progress,cancel):
    """One streaming pass per index; match exactly the former substring rule."""
    needles=[wr.dumps(oid) for oid in oids]
    for _,name,_ in db.execute('PRAGMA database_list').fetchall():
        if not name.startswith('cache'):continue
        for table, in db.execute(f"SELECT name FROM {name}.sqlite_master WHERE type='table' AND name IN ('views','lifecycle_projection','jst_result_projection')").fetchall():
            col='projection' if table=='views' else 'payload';total=db.execute(f'SELECT COUNT(*) FROM {name}.{table}').fetchone()[0]
            # Only keys are read for the common case. Exceptional cross-order payload
            # references retain the old substring semantics, but scan each row once.
            for i,(key,) in enumerate(db.execute(f'SELECT k FROM {name}.{table}').fetchall(),1):
                checkpoint(cancel);remove=any(n in key for n in needles)
                if not remove:
                    rowid,kind=db.execute(f'SELECT rowid,typeof({col}) FROM {name}.{table} WHERE k=?',(key,)).fetchone()
                    if kind=='text':
                        with db.blobopen(table,col,rowid,readonly=True,name=name) as raw:remove=storage.contains_text(raw,needles,cancel)
                    else:
                        # Retain the original type-error behavior for malformed caches.
                        raw=db.execute(f'SELECT {col} FROM {name}.{table} WHERE k=?',(key,)).fetchone()[0]
                        remove=any(n in raw for n in needles);del raw
                if remove:db.execute(f'DELETE FROM {name}.{table} WHERE k=?',(key,))
                if i%16==0 or i==total:progress(RowProgress('清理订单索引',i,total))


def clear_candidate_cache(db,oids,scopes=None):
    """Drop exact derived matching facts before their source revisions vanish."""
    aliases={r[1] for r in db.execute('PRAGMA database_list')};available=tables(db)
    if 'cache2' not in aliases or not db.execute("SELECT 1 FROM cache2.sqlite_master WHERE name='candidates'").fetchone():return
    import warehouse_execution as execution
    keys=set()
    for oid in oids:
        for revision,identity in db.execute('SELECT revision,digest FROM normal_revisions WHERE oid=?',(oid,)):
            # Both former parent-only formats could contain facts for this child.
            keys.add(digest(['signed',oid,revision,identity]));keys.add(digest(['signed',oid,revision,identity,None,None]))
        if 'warehouse_execution_revisions' in available:
            for warehouse,revision,identity,snapshot_digest in db.execute('SELECT warehouse,source_revision,identity_digest,snapshot_digest FROM warehouse_execution_revisions WHERE oid=?',(oid,)):
                if scopes is None or (oid,warehouse) in scopes:keys.add(digest(['signed',oid,revision,identity,warehouse,snapshot_digest]))
        # Read-only compatibility heads can already have child-specific keys
        # before the first lazily persisted warehouse snapshot is created.
        for head in execution.heads(db,[{'oid':oid}]):
            if selected_head(head,{oid},scopes):keys.add(digest(['signed',oid,head['revision'],head['digest'],head.get('warehouse'),head.get('snapshot_digest')]))
        if 'jst_generations' in available:
            for warehouse,gid,identity in db.execute('SELECT warehouse,gid,digest FROM jst_generations WHERE oid=?',(oid,)):
                if scopes is None or (oid,warehouse) in scopes:keys.add(digest(['generation-v2',gid,identity]))
    for key in keys:db.execute('DELETE FROM cache2.candidates WHERE k=?',(key,))

def execute(path,plan,ack_external=False,progress=lambda _:None,cancel=None):
    if plan.get('scopes'):
        return execute_scoped(path,plan,ack_external,progress,cancel)
    checkpoint(cancel)
    if plan['external'] and not ack_external:raise ValueError('请明确核对外部采购/已下单影响；此操作不撤销外部订单')
    with tempfile.TemporaryDirectory(prefix='yt-order-delete-') as temporary,closing(connect(path)) as db,closing(sqlite3.connect(Path(temporary)/'prepared.sqlite3')) as scratch:
        preflight(db,progress,cancel)
        initial_version=db.execute('PRAGMA main.data_version').fetchone()[0]
        prepared=prepare_rewrites(db,plan,scratch,progress,cancel)
        progress('准备完成，正在取得删除写锁…')
        journal_modes=begin_delete(db,progress,cancel)
        # Any concurrent main-DB commit invalidates this operation-local verified
        # reference set. The fallback rescans exact bytes under the writer lock.
        verified=scratch if db.execute('PRAGMA main.data_version').fetchone()[0]==initial_version else None
        if verified is not None and not scratch.in_transaction:scratch.execute('BEGIN')
        db.set_progress_handler(lambda:int(cancel is not None and cancel.is_set()),10000)
        try:
            chunks.require_current(db,cancel)
            latest=snapshot(db,plan['oids'],cancel,progress)
            if latest['parents']!=plan['parents'] or latest['token']!=plan['token']:raise wr.Conflict('订单修订或确认范围已变化，请重新核对删除范围')
            if latest['external']!=plan['external']:raise wr.Conflict('外部执行依据已变化，请重新核对删除影响')
            if verified is None:
                # Rebase drafts on the latest committed shared payload, not the preview.
                for name, in scratch.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():scratch.execute('DROP TABLE "'+name+'"')
                scratch.commit();prepared=prepare_rewrites(db,latest,scratch,progress,cancel)
            import deletion_barrier
            operation_id=deletion_barrier.mark(db,latest['parents'])
            available=tables(db);oids=set(plan['oids']);progress('正在删除关联单据，提交前仍可取消…')
            # Payment recognition stores exact order bindings separately from
            # lifecycle versions. Store aliases are shared configuration.
            if 'lifecycle_mappings' in available:
                for stage,name,raw in db.execute('SELECT stage,name,payload FROM lifecycle_mappings').fetchall():
                    if wr.loads(raw).get('head',{}).get('oid') in oids:db.execute('DELETE FROM lifecycle_mappings WHERE stage=? AND name=?',(stage,name))
            clear_candidate_cache(db,oids)
            if {'jst_active','jst_tasks','jst_preview_drafts'} & available:
                from jst_batches import deleting_orders
                deleting_orders(db,((oid,None) for oid in oids),cancel,executed=set(map(tuple,latest['executed'])))
            from jst_auto_order_store import delete_orders
            delete_orders(db,((oid,None) for oid in oids))
            prune_purchases(db,latest['docs'],oids,cancel)
            if 'automation_tasks' in available:
                for task,raw in db.execute('SELECT id,payload FROM automation_tasks').fetchall():
                    if wr.loads(raw).get('order_ref') in oids:
                        if 'automation_events' in available:db.execute('DELETE FROM automation_events WHERE task=?',(task,))
                        db.execute('DELETE FROM automation_tasks WHERE id=?',(task,))
            for table in ('lifecycle_routes','lifecycle_versions','lifecycle_events','merchant_feedback','followup_notes','archive_visibility','normal_events','normal_revisions','normal_orders','warehouse_execution_revisions','jst_active','jst_generations','jst_locks','jst_events'):
                if table in available:
                    for oid in oids:db.execute(f'DELETE FROM {table} WHERE oid=?',(oid,))
            apply_rewrites(db,scratch,prepared,dict.fromkeys(h['day'] for h in plan['parents']),progress,cancel)
            for id,raw in latest['ax']:
                p=wr.loads(raw);gone=[i for i in p['items'] if (i.get('head') or i.get('basis') or {}).get('oid') in oids];p['items']=[i for i in p['items'] if i not in gone]
                if not p['items']:
                    db.execute('DELETE FROM ax.ax_workflow_events WHERE id=?',(id,))
                    db.execute('DELETE FROM ax.ax_workflows WHERE id=?',(id,))
                else:
                    from aoxiang_workflow_state import reconcile
                    for n,i in enumerate(p['items']):i['position']=n
                    if 'dispatch_keys' in p:p['dispatch_keys']=[k for k in p['dispatch_keys'] if k in {i['key'] for i in p['items']}]
                    scrub_workflow_events(db,id,gone)
                    p=reconcile(p);p['sequence']+=1;p['updated_at']=time.time()
                    db.execute('UPDATE ax.ax_workflows SET state=?,payload=? WHERE id=?',(p['state'],wr.dumps(p),id))
                    db.execute('INSERT INTO ax.ax_workflow_events VALUES(?,?,?)',(id,p['sequence'],wr.dumps({'at':p['updated_at'],'event':'REMOVED_SELECTED_ORDER_ITEMS','state':p['state'],'message':p['message']})))
            if 'ax' in [r[1] for r in db.execute('PRAGMA database_list')]:
                for id,raw in db.execute('SELECT id,payload FROM ax.ax_schedules').fetchall():
                    if wr.loads(raw).get('basis',{}).get('oid') in oids:db.execute('DELETE FROM ax.ax_schedules WHERE id=?',(id,))
            collect_shared(db,Path(path).parent,cancel,progress,verified=verified)
            clear_indexes(db,oids,progress,cancel)
            checkpoint(cancel)
        except BaseException:
            db.set_progress_handler(None,0);db.rollback();checkpoint(cancel);raise
        db.set_progress_handler(None,0)
        commit_delete(db,[operation_id],progress)
    from lifecycle_recovery import prune_after_delete
    prune_after_delete(path)
    return {'deleted':len(plan['parents']),'orders':[h['number'] for h in plan['parents']],'operation_id':operation_id,'component_cleanup_pending':True,'journal_modes':journal_modes}

def execute_scoped(path,plan,ack_external=False,progress=lambda _:None,cancel=None):
    """Atomic exact-child deletion; surviving signed heads stay byte-identical."""
    import warehouse_execution as execution
    import deletion_barrier
    checkpoint(cancel)
    if plan['external'] and not ack_external:raise ValueError('请明确核对外部采购/已下单影响；此操作不撤销外部订单')
    scopes={(h['oid'],h['warehouse']) for h in plan['scopes']};oids=set(plan['oids']);full=set(plan['full_oids'])
    chosen=lambda h:selected_head(h,oids,scopes)
    with tempfile.TemporaryDirectory(prefix='yt-child-delete-') as temporary,closing(connect(path)) as db,closing(sqlite3.connect(Path(temporary)/'prepared.sqlite3')) as scratch:
        preflight(db,progress,cancel)
        version=db.execute('PRAGMA main.data_version').fetchone()[0]
        prepared=prepare_scoped_rewrites(db,plan,scratch,progress,cancel)
        progress('准备完成，正在取得分仓删除写锁…')
        journal_modes=begin_delete(db,progress,cancel)
        verified=scratch if db.execute('PRAGMA main.data_version').fetchone()[0]==version else None
        if verified is not None and not scratch.in_transaction:scratch.execute('BEGIN')
        db.set_progress_handler(lambda:int(cancel is not None and cancel.is_set()),10000)
        try:
            chunks.require_current(db,cancel)
            latest=scoped_snapshot(db,plan['scopes'],cancel,progress)
            if latest['token']!=plan['token'] or latest['full_oids']!=plan['full_oids']:raise wr.Conflict('所选仓签发或删除范围变化，请重新核对')
            if latest['external']!=plan['external']:raise wr.Conflict('外部执行依据已变化，请重新核对删除影响')
            if db.execute('PRAGMA main.data_version').fetchone()[0]!=version:
                for name, in scratch.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():scratch.execute('DROP TABLE "'+name+'"')
                scratch.commit();prepared=prepare_scoped_rewrites(db,latest,scratch,progress,cancel)
            clear_candidate_cache(db,oids,scopes)
            operations=[]
            if full:operations.append(deletion_barrier.mark(db,[p for p in plan['parents'] if p['oid'] in full]))
            partial=[h for h in plan['scopes'] if h['oid'] not in full]
            if partial:
                operation=deletion_barrier.mark_warehouses(db,partial);operations.append(operation)
                for oid in dict.fromkeys(h['oid'] for h in partial):execution.ensure_parent(db,oid,progress,cancel)
                for head in partial:execution.retire(db,head['oid'],head['warehouse'],operation)
            # Upgrade only identities proven by the existing workflow item.
            # Legacy package payloads themselves are left to component cleanup.
            for _,raw in latest['ax']:
                for item in wr.loads(raw)['items']:
                    head=item.get('head') or item.get('basis') or {};package=item.get('package') or {}
                    if chosen(head) and isinstance(package,dict) and package.get('id'):
                        db.execute('INSERT OR IGNORE INTO warehouse_component_packages VALUES(?,?,?)',(package['id'],head['oid'],head['warehouse']))
            progress('正在删除所选仓关联单据，提交前仍可取消…');available=tables(db)
            if 'lifecycle_mappings' in available:
                for stage,name,raw in db.execute('SELECT stage,name,payload FROM lifecycle_mappings').fetchall():
                    if chosen(wr.loads(raw).get('head',{})):db.execute('DELETE FROM lifecycle_mappings WHERE stage=? AND name=?',(stage,name))
            if {'jst_active','jst_tasks','jst_preview_drafts'} & available:
                from jst_batches import deleting_orders
                deleting_orders(db,scopes,cancel,executed=set(map(tuple,latest['executed'])))
            from jst_auto_order_store import delete_orders
            delete_orders(db,scopes)
            prune_purchases(db,latest['docs'],oids,cancel,scopes)
            for table in ('lifecycle_versions','lifecycle_events','followup_notes','archive_visibility','jst_active','jst_generations','jst_locks','jst_events'):
                if table in available:
                    for oid,warehouse in scopes:db.execute(f'DELETE FROM {table} WHERE oid=? AND warehouse=?',(oid,warehouse))
            if 'normal_events' in available:
                for key,oid,raw in db.execute('SELECT id,oid,detail FROM normal_events').fetchall():
                    if oid in full or chosen({'oid':oid,**wr.loads(raw)}):db.execute('DELETE FROM normal_events WHERE id=?',(key,))
            for oid in oids-full:_prune_legacy_feedback(db,oid,{w for o,w in scopes if o==oid},progress,cancel)
            for table in ('lifecycle_routes','merchant_feedback','normal_events','normal_revisions','normal_orders','warehouse_execution_revisions'):
                if table in available:
                    for oid in full:db.execute(f'DELETE FROM {table} WHERE oid=?',(oid,))
            if 'warehouse_execution_heads' in available:
                for oid in full:db.execute("UPDATE warehouse_execution_heads SET state='deleted',epoch=epoch+1 WHERE oid=?",(oid,))
            apply_scoped_rewrites(db,scratch,prepared,progress,cancel)
            for id,raw in latest['ax']:
                p=wr.loads(raw);gone=[item for item in p['items'] if chosen(item.get('head') or item.get('basis') or {})]
                if not gone:continue
                p['items']=[item for item in p['items'] if item not in gone]
                if not p['items']:
                    db.execute('DELETE FROM ax.ax_workflow_events WHERE id=?',(id,));db.execute('DELETE FROM ax.ax_workflows WHERE id=?',(id,))
                else:
                    from aoxiang_workflow_state import reconcile
                    for n,item in enumerate(p['items']):item['position']=n
                    if 'dispatch_keys' in p:p['dispatch_keys']=[k for k in p['dispatch_keys'] if k in {item['key'] for item in p['items']}]
                    scrub_workflow_events(db,id,gone,scoped=True);p=reconcile(p);p['sequence']+=1;p['updated_at']=time.time()
                    db.execute('UPDATE ax.ax_workflows SET state=?,payload=? WHERE id=?',(p['state'],wr.dumps(p),id))
                    db.execute('INSERT INTO ax.ax_workflow_events VALUES(?,?,?)',(id,p['sequence'],wr.dumps({'at':p['updated_at'],'event':'REMOVED_SELECTED_WAREHOUSE_ITEMS','state':p['state'],'message':p['message']})))
            if 'ax' in {r[1] for r in db.execute('PRAGMA database_list')}:
                for id,raw in db.execute('SELECT id,payload FROM ax.ax_schedules').fetchall():
                    if chosen(wr.loads(raw).get('basis',{})):db.execute('DELETE FROM ax.ax_schedules WHERE id=?',(id,))
            if 'automation_tasks' in available:
                for key,raw in db.execute('SELECT id,payload FROM automation_tasks').fetchall():
                    value=wr.loads(raw);head=value.get('head') or {'oid':value.get('order_ref'),'warehouse':value.get('warehouse')}
                    if head.get('oid') in full or chosen(head):
                        if 'automation_events' in available:db.execute('DELETE FROM automation_events WHERE task=?',(key,))
                        db.execute('DELETE FROM automation_tasks WHERE id=?',(key,))
            clear_indexes(db,oids,progress,cancel);collect_shared(db,Path(path).parent,cancel,progress,verified=verified)
            checkpoint(cancel)
        except BaseException:
            db.set_progress_handler(None,0);db.rollback();checkpoint(cancel);raise
        db.set_progress_handler(None,0)
        commit_delete(db,operations,progress)
    from lifecycle_recovery import prune_after_delete
    prune_after_delete(path)
    return {'deleted':len(plan['scopes']),'orders':[h['number'] for h in plan['scopes']],'operation_id':operations[0],'operation_ids':operations,'component_cleanup_pending':True,'journal_modes':journal_modes,'scopes':[{'oid':h['oid'],'warehouse':h['warehouse']} for h in plan['scopes']]}


def delete_job(path,day,revision,progress=lambda _:None,cancel=None):
    import order_lifecycle as lc
    with closing(connect(path)) as db:
        lc.begin(db,cancel)
        try:
            chunks.require_current(db,cancel)
            row=db.execute('SELECT revision FROM jobs WHERE day=?',(day,)).fetchone()
            if not row or row[0]!=revision:raise wr.Conflict('草稿已变化，请重新查看后删除')
            db.execute('DELETE FROM jobs WHERE day=?',(day,))
            if 'normal_orders' in tables(db):collect_shared(db,Path(path).parent,cancel,progress)
            checkpoint(cancel);progress(CommitProgress(True,deleting=True));db.commit()
        except BaseException:db.rollback();raise
        else:progress(CommitProgress(False,deleting=True))
