"""Independent file checking and bounded, ordered spawn scheduling. No Qt/config writes."""
from __future__ import annotations
from datetime import date, datetime
import copy,multiprocessing
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor,wait,FIRST_COMPLETED
import engine
from runtime_support import checkpoint,Cancelled


_CELL_TYPES = frozenset((str,int,float,bool,type(None)))


def check_file(index,path,*,store=None,allowed=None,expected=None,cancel=None,operating=None,root=None,scheduled_scalars=False,verified=None):
    """Top-level spawn target. Only original sequence number and resolved path cross in."""
    report={'path':path,'rows':0,'stores':0,'error':''}
    try:
        if operating is None:
            from operating_data.activity import record
            record('business_parse',size=Path(path).stat().st_size,root=root)
            before=engine.adapter.digest(Path(path))
            if expected is not None and before!=expected:raise ValueError('已验收文件校验值变化')
        cfg=engine.config();sf=cfg['sales_fields']
        counts={}
        def code_for(raw):
            code,error=engine.adapter.identifier(raw.get(sf['store_code']))
            if error:raise ValueError(f"第{raw['_row']}行门店编码无效：{error}；请使用文本编码")
            return code
        def include(raw):
            checkpoint(cancel)
            code=code_for(raw)
            if code not in allowed:raise ValueError('下载文件包含未获验收的门店：'+code)
            counts[code]=counts.get(code,0)+1
            return code==store
        required=[sf[k] for k in ['store_code','sku','daily14','sales7','sales30','stock','inbound','stockout_days']]
        selected=include if store is not None else None
        if operating is None:
            sheet,heads,rows,info=engine.read_identified(path,'sales',required,include=selected)
            if before!=engine.adapter.digest(Path(path)):raise ValueError('读取期间文件变化，请保存后重试。')
        else:
            from operating_data.readers import sales
            before,(sheet,heads,rows,info)=sales(operating,root,required,selected,cancel,expected,path,
                                                **({'verified':verified} if verified is not None else {}))
        return stage(index,path,report,before,operating,sheet,heads,rows,info,sf,store,counts,scheduled_scalars)
    except Cancelled:raise
    except Exception as exc:
        report['error']=str(exc)
        return {'index':index,'report':report}




def stage(index,path,report,before,operating,sheet,heads,rows,info,sf,store,counts,scheduled_scalars):
    """Shared row checks. Never grants an operating reference on its own."""
    def code_for(raw):
        code,error=engine.adapter.identifier(raw.get(sf['store_code']))
        if error:raise ValueError(f"第{raw['_row']}行门店编码无效：{error}；请使用文本编码")
        return code
    ambiguous=set(sf.values()) & set(info['duplicate_unused_headers'])
    if ambiguous:raise ValueError('已映射表头重复：'+ '、'.join(sorted(ambiguous)))
    staged=[];names={};verified={}
    for position,raw in enumerate(rows):
        code=code_for(raw)
        sku,sku_error=engine.adapter.identifier(raw.get(sf['sku']))
        # Both adapters return a fresh list of row dictionaries. Release
        # each consumed slot in this worker. Keep original coordinates in
        # staged records, and still deep-copy non-scalar cell types.
        if scheduled_scalars and type(rows) is list:
            rows[position]=None
        if not (scheduled_scalars and type(raw) is dict and all(
                type(v) in _CELL_TYPES for v in raw.values())):
            raw=copy.deepcopy(raw)
        values={k:v for k,v in raw.items() if k!='_row'}
        values['基础单位']=raw.get('基础单位',raw.get('库存单位',raw.get('单位类型')))
        # Invalid SKU rows remain distinct and are diagnosed by the original adapter.
        key=(code,sku if not sku_error else f"待核:{path}:{raw['_row']}")
        staged.append((key,{'values':values,'path':path,'sheet':sheet,'row':raw['_row']}))
        names.setdefault(code,str(raw.get(sf['store_name']) or code))
        proof = verified.setdefault(code, {'rows':0, 'days':set()})
        proof['rows'] += 1
        for field in ('资料日期','数据日期','统计日期','业务日期'):
            stated = raw.get(field)
            if isinstance(stated, datetime):
                stated = stated.date()
            if isinstance(stated, date):
                proof['days'].add(stated.isoformat())
            elif isinstance(stated, str):
                try:
                    proof['days'].add(date.fromisoformat(stated.strip()).isoformat())
                except ValueError:
                    pass
    if not staged:raise ValueError('文件没有商品记录。')
    if operating:
        if set(verified)!={operating['ref']['access']['scope']}:
            raise ValueError('明细归属与冻结版本范围不符')
        if operating['mode']=='active':
            report['operating']=operating
    report.update(rows=sum(counts.values()) if store is not None else len(staged),
                  stores=len(counts) if store is not None else len(names))
    report['verified_stores'] = {code: {'rows': proof['rows'], 'days': sorted(proof['days'])}
                                 for code, proof in verified.items()}
    if store is not None:
        report.update(rows_by_store=counts, source='翱象采集')
    return {'index':index,'report':report,'staged':staged,'names':names,'headers':sorted(heads|{'基础单位'}),'hash':before}


def checked_files(paths,progress=lambda s:None,cancel=None,*,task=check_file,reservation_floor=0):
    from host_admission import admitted, MIB
    sizes=[]
    for path in paths:
        try:
            n=Path(path).stat().st_size
        except OSError:
            n=0
        sizes.append(max(256*MIB,20*n,reservation_floor))
    if not sizes:
        return
    with admitted('import',sum(sorted(sizes)[-2:]),cancel,progress) as grant:
        serial=any(grant.sample[k] is None for k in ('commit','physical'))
        yield from _checked_files(paths,progress,cancel,task=task,serial=serial)


def _checked_files(paths,progress,cancel,*,task,serial):
    """At most two unmerged tasks. Completion order never controls merge order.

    Cancellation stops submission, cancels unstarted futures, discards results and
    joins running read-only tasks. No unsafe thread/process termination is used.
    The keyword-only task seam is for deterministic spawn tests, not UI settings.
    """
    if len(paths)==1 or serial:
        for index,path in enumerate(paths):
            checkpoint(cancel);progress('读取补货建议：'+Path(path).name)
            result=task(index,path);checkpoint(cancel);yield result
        return
    checkpoint(cancel)
    from worker_diagnostics import prepare_pool_worker
    pool=ProcessPoolExecutor(max_workers=2,mp_context=multiprocessing.get_context('spawn'),
                             initializer=prepare_pool_worker)
    pending={};ready={};submit=0;merge=0
    try:
        while merge<len(paths):
            checkpoint(cancel)
            while submit<len(paths) and len(pending)+len(ready)<2:
                checkpoint(cancel);progress('读取补货建议：'+Path(paths[submit]).name)
                future=pool.submit(task,submit,paths[submit]);pending[future]=submit;submit+=1
            done,_=wait(pending,timeout=.05,return_when=FIRST_COMPLETED)
            checkpoint(cancel)
            for future in done:
                index=pending.pop(future)
                # Unexpected process/pickle failures abort the batch, never a success report.
                result=future.result()
                if result['index']!=index:raise RuntimeError('文件检查进程返回序号错误')
                ready[index]=result
            while merge in ready:
                checkpoint(cancel);result=ready.pop(merge);merge+=1
                yield result
                del result
    finally:
        for future in pending:future.cancel()
        pool.shutdown(wait=True,cancel_futures=True)
