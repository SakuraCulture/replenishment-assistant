"""Read/preview only batch orchestration. All quantity rules stay in the service.

Whole source orders are never summed across files. A duplicate target/stage must
be resolved by selecting one candidate before preview. File order is retained;
within each target only the necessary lifecycle dependency order is applied.
"""
from io_stages import timed
import copy
from pathlib import Path
import lifecycle_io as io
import order_lifecycle as service
import work_repository as wr
from runtime_support import checkpoint
from export_progress import RowProgress


def automatic_specs(info, stage=None):
    """Only unambiguous headers; no filename/date/SKU similarity inference."""
    specs=[];unresolved=[]
    paid={s['sheet']:s for s in io.payment_specs(info)}
    for sheet in info['sheets']:
        choices=[]
        tagged=info.get('properties',{}).get('补货助手生命周期环节') or info.get('properties',{}).get('补货助手最低模板')
        for s in ([stage] if stage else [tagged] if tagged in io.ALL_STAGES else io.STAGES):
            if s=='payment' and sheet['sheet'] in paid:
                choices.append((s,paid[sheet['sheet']]))
                continue
            mapping=io.auto_mapping(s,sheet['headers'])
            if all(mapping.get(f) is not None for f in io.required(s) if f!='数量单位'):
                choices.append((s,{**info,**sheet,'mapping':mapping,'defaults':{'数量单位':'库存单位'}}))
        if len(choices)==1:
            s,spec=choices[0];specs.append((s,{**spec,'order_number_only':True}))
        else:unresolved.append(sheet['sheet'])
    return specs,unresolved


def group_scan(scanned):
    groups={}
    for row in scanned['rows']:
        source=row.get('source_order')
        identity=([row.get('signed_number'),*[source.get(k) for k in ('内部订单号','线上订单号','店铺名称','买家账号','平台站点')]]
                  if source else [row.get(k) for k in ('signed_number','store','warehouse','document_number','document_date')])
        groups.setdefault(wr.dumps(identity),[]).append(row)
    return [{'scan':{**scanned,'rows':rows},'target':None,'selected':True} for rows in groups.values()]

def split_document(document,indices,target):
    """User-selected rows only; no positional inference. Preserve row order."""
    rows=document['scan']['rows'];selected=set(indices)
    if not selected or any(type(i) is not int or i<0 or i>=len(rows) for i in selected):raise ValueError('请选择要划入该订单的记录')
    for i in selected:
        r=rows[i]
        if r.get('signed_number') and r['signed_number']!=target['number']:raise ValueError('记录已有明确单号，不能改绑其他订单')
        refs=r.get('identity_candidates')
        if refs and target['number'] not in {e['number'] for e in refs}:raise ValueError('目标订单不在隐藏页候选范围')
        if r.get('store') and r['store']!=target['store'] or r.get('warehouse') and r['warehouse']!=target['warehouse']:raise ValueError('记录的门店或仓与目标订单不一致')
    groups=[]
    for include in (True,False):
        positions=[i for i in range(len(rows)) if (i in selected)==include]
        if positions:groups.append((positions[0],{**document,'scan':{**document['scan'],'rows':[rows[i] for i in positions]},'target':copy.deepcopy(target) if include else None}))
    return [d for _,d in sorted(groups,key=lambda item:item[0])]


@timed
def read(paths, stage=None, progress=lambda _:None, cancel=None):
    """Return successes and explicit unresolved files; caller must resolve/exclude."""
    documents=[];issues=[];files=[];seen=set()
    for i,path in enumerate(dict.fromkeys(str(Path(p).resolve()) for p in paths)):
        checkpoint(cancel);progress(RowProgress(f'识别单据 {i+1}/{len(paths)}：{Path(path).name}',i,len(paths)))
        try:
            info=io.inspect([path],progress,cancel)[0]
            if info['sha'] in seen:
                files.append({'path':path,'name':info['name'],'status':'内容完全重复，未重复读取','sheets':[]});continue
            seen.add(info['sha']);specs,unknown=automatic_specs(info,stage)
            # Unknown sheets are not silently discarded, including empty sheets.
            if unknown:issues.append({'info':info,'stage':stage,'message':'工作表未明确识别：'+'、'.join(unknown)})
            scans={}
            for s,spec in specs:scans.setdefault(s,[]).append(spec)
            pending=[]
            for s,ss in scans.items():pending.extend(group_scan(io.scan(s,ss,progress,cancel)))
            documents.extend(pending)
            files.append({'path':path,'name':info['name'],'status':'已识别' if not unknown else '需核对读取范围',
                          'sheets':[(s,p['sheet']) for s,p in specs],'unidentified':unknown})
        except Exception as exc:
            from runtime_support import Cancelled
            if isinstance(exc,Cancelled):raise
            issues.append({'path':path,'stage':stage,'message':str(exc)})
            files.append({'path':path,'name':Path(path).name,'status':'读取未完成','sheets':[]})
    return {'documents':documents,'issues':issues,'files':files}


def import_targets(path,documents,progress=lambda _:None,cancel=None):
    numbers=set()
    for document in documents:
        for row in document['scan']['rows']:
            checkpoint(cancel)
            if not row.get('signed_number'):
                return service.current_targets(path,progress,cancel)
            numbers.add(row['signed_number'])
    return service.current_targets(path,progress,cancel,numbers=numbers)


def refresh_selected_demand(path,documents,progress=lambda _:None,cancel=None):
    """Explicit re-preview, retaining store, signing, visibility, file and selection.
    Change only the return/operations stamp of each selected target, never its identity.
    """
    from contextlib import closing
    from order_keys import current_demand_basis
    from purchases import validate_head
    result=[]
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        for doc in documents:
            checkpoint(cancel)
            h=doc.get('target')
            if doc.get('selected',True):
                if doc['scan']['stage'] not in ('return','operations'):
                    raise ValueError('仅可重新核对回传或运营签发。请返回原环节选单。')
                if h:
                    validate_head(db,h)
                    if h['revision']!=h.get('current_revision',h['revision']):
                        raise wr.Conflict(h['number']+' 的签发版本已变化，请返回原环节重新选单。')
                    doc={**doc,'target':{**h,'demand_basis':current_demand_basis(db,h)}}
            result.append(doc)
    return result


@timed
def prepare(path, documents, scope=None, progress=lambda _:None, cancel=None):
    selected=[copy.deepcopy(d) for d in documents if d.get('selected',True)]
    if not selected:raise ValueError('尚未选择要保存的完整单据')
    grouped={};seen=set()
    allowed={h['number'] for h in scope} if scope is not None else None
    for d in selected:
        checkpoint(cancel);scan=d['scan'];target=d.get('target')
        numbers={r.get('signed_number') or (target or {}).get('number') for r in scan['rows']}
        if len(numbers)!=1 or not next(iter(numbers)):raise ValueError('请为缺号的完整来源订单选择补货单号')
        number=next(iter(numbers))
        if target and number!=target['number']:raise ValueError('文件单号与所选订单不一致')
        if allowed is not None and number not in allowed:raise ValueError('资料超出勾选订单范围：'+number)
        identity=(number,scan['stage'])
        if identity in seen:raise ValueError(number+' 的'+io.TITLES[scan['stage']]+'有多份候选，请只勾选一份完整单据；不会拼单或累加')
        seen.add(identity);grouped.setdefault(number,[]).append(d)
    plans=[];files={};staged={};count=len(selected)
    for group in grouped.values():
        for d in sorted(group,key=lambda x:io.ALL_STAGES.index(x['scan']['stage'])):
            checkpoint(cancel)
            try:
                result=service.prepare_numbered(path,d['scan'],d.get('target'),progress,cancel,staged=staged,_owned=True)
            except ValueError as exc:
                # Worker errors cross the UI boundary as strings. Include the
                # failing source here, not the currently highlighted UI row.
                from lifecycle_duplicates import document_context
                kind=wr.Conflict if isinstance(exc,wr.Conflict) else ValueError
                raise kind(document_context(d)+'\n环节：'+io.TITLES[d['scan']['stage']]+'\n'+str(exc)) from exc
            if len(result['plans'])!=1:raise ValueError('来源单据未按完整目标订单分组')
            p=result['plans'][0]
            # Validate an explicitly selected scope against its frozen snapshot too.
            if scope is not None:
                h=next(h for h in scope if h['number']==p['head']['number'])
                if (h['revision'],h['digest'])!=(p['head']['revision'],p['head']['digest']):raise wr.Conflict('所选订单已重新签发，请刷新后核对')
            plans.append(p);staged[(*service.key(p['head']),p['stage'])]=service.staged_document(p)
            files.update({f['sha']:f for f in result['files']})
            progress(RowProgress(f'核对单据 {len(plans)}/{count}',len(plans),count))
    return {'plans':plans,'files':list(files.values())}

def export_signed(path,heads,folder,progress=lambda _:None,cancel=None):
    """Existing immutable signed export, in explicit selected-order sequence."""
    from history_read import repository
    import os,uuid,export_settings,normal_delivery,normal_exports,purchases,warehouse_execution
    import storage_chunks
    from warehouse_orders import child_number
    from contextlib import closing
    repo=repository(path);files=[];targets=set()
    # Export appends an audit event. Reuse the normal work connection without
    # repository initialization/migration; a read-only projection cannot log.
    work=wr.Repository.__new__(wr.Repository);work.path=Path(path).resolve();repo.work=work
    batch_id=uuid.uuid4().hex
    protection = (export_settings.issued_protection_for(path)
                  if any(head.get('kind') != 'material' for head in heads) else None)
    for i,h in enumerate(heads):
        try:
            checkpoint(cancel);progress(RowProgress(f'导出签发单 {i+1}/{len(heads)}',i,len(heads)))
            if h.get('kind')=='material':
                from material_exports import export
                files.append(export(path,repo,h,folder,progress,cancel))
                continue
            with closing(purchases.connect(path)) as db:
                db.execute('BEGIN')
                purchases.validate_head(db,h)
                if warehouse_execution.has_parent(db,h['oid']):
                    _, digest, saved, blob = warehouse_execution.active_snapshot_source(db,h)
                    parent = db.execute('SELECT day,store,number FROM normal_orders WHERE oid=?',(h['oid'],)).fetchone()
                    if (not parent or parent[:2] != (h['day'],h['store']) or
                            child_number(parent[2],h['warehouse']) != h['number'] or
                            h.get('snapshot_digest',digest) != digest):
                        raise wr.Conflict('原仓单身份或签发快照已变化，请刷新')
                    field = ('result','store_name')
                    store_name = storage_chunks.load(blob,db,paths=[field],binding=digest)[field]
                    order = {**h, 'parent_number':parent[2], 'snapshot_digest':digest, 'saved':saved}
                else:
                    order=repo.get(h['day'],h['store'],h['revision'],view='export')
                    if not order or any(order[k]!=h[k] for k in ('oid','revision','digest')):
                        raise wr.Conflict('原签发修订身份已变化，请刷新')
                    store_name=order['payload']['result']['store_name']
            target=(Path(folder)/normal_exports.filename(order,h['warehouse'],store_name=store_name)).resolve()
            normalized=os.path.normcase(str(target))
            if normalized in targets:raise ValueError('本批次门店文件名重复，请分次导出并指定不同目录；此前完成文件保留')
            targets.add(normalized)
            files.extend(normal_delivery.export_signed(repo,order,target,[h['warehouse']],progress,cancel,
                                                       reuse_original=True, batch_id=batch_id,
                                                       issued_protection=protection))
        except Exception as exc:
            raise RuntimeError('原签发不变。此前已导出文件：'+('、'.join(files) or '无')+
                               '；本次中断订单：'+h['number']+'；尚未开始：'+
                               ('、'.join(x['number'] for x in heads[i+1:]) or '无')+
                               '。中断订单的文件状态见下方；请仅重试未完成订单。\n'+str(exc)) from exc
    return files
