"""Stock-only AX observation. No purchasing, route selection or recommendation generation."""
from datetime import date, datetime, timedelta, timezone
from collections import defaultdict

from aoxiang_acquisition import verify_loaded
from input_adapter import identifier, numeric
from operating_data.readers import checked, paths_for
from product_strategy_identity import unit_names
from runtime_support import checkpoint
from strategy_reference import Advice
from strategy_stock import fixed
from strategy_trial_store import signature, folder, read, save

DATE_FIELDS=('资料日期','数据日期','统计日期','业务日期')


def verify_day(day, item, dates, has_column):
    """Use an accepted export day only when no worksheet date is provided.
    Neither file time nor collection time is an inventory timestamp.
    """
    if item.get('acquisition_date') and item['acquisition_date']!=day:
        raise ValueError('原导出业务日不符')
    if has_column:
        if dates!={day}:raise ValueError('原件业务日期缺失或冲突')
        return '原表日期'
    if not (item.get('acquisition_date')==day and item.get('task_id') and item.get('run_id')):
        raise ValueError('原件和原导出回执不能证明本店业务日')
    try:
        stamp=datetime.fromisoformat(item.get('collected_at') or '')
        if not stamp.tzinfo or stamp.astimezone(timezone(timedelta(hours=8))).date().isoformat()!=day:
            raise ValueError()
    except (TypeError,ValueError):
        raise ValueError('原导出回执采集日期待核') from None
    return '原任务回执日期'


def sheet_date(values):
    days=set()
    for name in DATE_FIELDS:
        if name not in values:continue
        value=values[name]
        if isinstance(value,datetime):value=value.date()
        if value is None or value=='':continue
        try:days.add(date.fromisoformat(str(value).strip()).isoformat())
        except ValueError:raise ValueError('原表业务日期无法核实') from None
    return days


def project(value,paths,store,skus,day,cancel):
    import engine
    source=value['files'][0]
    path=paths[0]
    data=checked(0,path,sources=getattr(paths,'choices',{}),store=store,allowed={store},
                 cancel=cancel,expected=source['sha256'])
    report=data['report']
    if report['error']:raise ValueError(report['error'])
    verify_loaded(value,dict(intake=dict(hashes={path:data['hash']},files=[report])))
    if source.get('rows') is not None and source['rows']!=report['rows']:
        raise ValueError('原件行数与回执不符')
    fields=engine.config()['sales_fields']
    has_column=bool(set(data['headers']).intersection(DATE_FIELDS))
    days=set()
    groups=defaultdict(list)
    for i,(_,line) in enumerate(data['staged']):
        if i%512==0:checkpoint(cancel)
        row=line['values']
        if has_column:
            proof=sheet_date(row)
            if not proof:raise ValueError('原表部分记录缺业务日期')
            days.update(proof)
        sku,why=identifier(row.get(fields['sku']))
        if why or sku not in skus:continue
        qty=[numeric(row.get(fields[k])) for k in ('stock','inbound')]
        groups[sku].append([row.get('基础单位'),*qty])
    return dict(proof=verify_day(day,source,days,has_column),groups=dict(groups))


def evaluate(groups,catalog):
    products=catalog.validation(groups) if catalog else {}
    facts={}
    for sku,items in groups.items():
        prod=products.get(sku)
        if not prod or prod.get('issue'):
            facts[sku]=dict(stock_issue='商品身份或目录待核')
            continue
        units=unit_names([prod.get('unit'),*(r[0] for r in items)])
        if len(units)>1:
            facts[sku]=dict(stock_issue='策略与库存单位不符')
            continue
        pairs={(fixed(k),fixed(l)) for _,k,l in items}
        if len(pairs)!=1:
            facts[sku]=dict(stock_issue='多条来源库存或在途冲突')
            continue
        a,t=pairs.pop()
        row=dict(unit=next(iter(units),''),available=a,transit=t,inventory_only=True)
        if len(items)>1 and a is not None and t is not None:
            row['stock_issue']='多条来源库存相同，只计一次'
        facts[sku]=row
    return facts


def prepare(repo,day,store,skus,job,item,merchant,mapping,catalog,cancel,*,explicit=False):
    """Validate provenance and the live file again even on a cache hit."""
    result=item['result']
    if (job['context']['day']!=day or item['state']!='SUCCEEDED' or item['warehouse_code']!=store
            or job['command']['account_binding']['merchant_code']!=merchant
            or (result.get('task_id')!=item.get('task_id') and not (result.get('reused') is True and not item.get('task_id')))):
        raise ValueError('原任务、企业、业务日或门店不一致')
    from operating_data.eligibility import local_authority,check_receipt
    from operating_data.audit import token
    authority=local_authority(repo.path.parent)
    authority.check(job,store)
    check_receipt(job,item,day,store)
    if mapping!=token(authority.account,store,authority.targets[store]):
        raise ValueError('门店绑定已变化，请刷新本地显示')
    ref=Advice(repo.path,day,store,job['id'],result['sha256'])
    value=ref.receipt(explicit_intake=explicit)
    source=value['files'][0]
    if (value['context']['day']!=day or value['request']!=job['command']
            or any(source.get(k)!=result.get(k) for k in ('task_id','run_id','acquisition_date','collected_at','rows','sha256','account_binding'))):
        raise ValueError('原导出回执已变化')
    paths=paths_for(value,use='strategy')
    key=signature('inventory-receipt/2',merchant,day,store,mapping,job['id'],source,sorted(skus))
    home=folder(repo).resolve()
    cache=read(home,'inventory',key)
    if not cache or cache.get('key')!=key:
        cache=None
    if cache and source.get('operating'):
        # Cached SKU facts must never conceal a missing, revoked or altered version.
        from operating_data.readers import _scope
        from operating_data.activity import record
        center,proof,access,use,_=_scope(source['operating'],repo.path.parent,'ax',source['sha256'])
        center.verify(proof,access,use,cancel=cancel)
        record('verified_inventory_hit',root=center.root,ref=proof['dataset'],use=use)
    return home,key,cache,(value,paths,store,skus,day)


def finish(item,catalog,cancel,parsed=None):
    home,key,cache,args=item
    if cache is None:
        cache=dict(parsed if parsed is not None else project(*args,cancel),key=key)
        checkpoint(cancel)
        try:save(home,'inventory',key,cache)
        except (ValueError,OSError):pass
    return evaluate(cache['groups'],catalog),cache['proof']


def from_receipt(repo,day,store,skus,job,item,merchant,mapping,catalog,cancel):
    return finish(prepare(repo,day,store,skus,job,item,merchant,mapping,catalog,cancel,explicit=True),catalog,cancel)


def project_all(repo,day,targets,available,merchant,allowed,wanted,catalog,cancel,progress):
    """Share the existing two-file spawn limit, preserving receipt order on every outcome."""
    from concurrent.futures import ProcessPoolExecutor,wait
    from runtime_support import Cancelled
    from worker_diagnostics import prepare_pool_worker
    import multiprocessing
    pool=None
    pending=[]
    done=0
    def take():
        nonlocal done
        s,job,it,prepared,future,error=pending.pop(0)
        done+=1
        if error:return s,job,it,None,error
        try:
            if future:
                while not future.done():
                    checkpoint(cancel)
                    wait([future],timeout=.1)
            result=finish(prepared,catalog,cancel,future.result() if future else None)
            return s,job,it,result,None
        except Cancelled:raise
        except Exception as exc:return s,job,it,None,str(exc)

    tasks=[(s,job,it) for s in targets if merchant and s in allowed for job,it in available.get(s,())
           if not wanted.get(s) or job['id']==wanted[s]]
    try:
        for s,job,it in tasks:
            checkpoint(cancel)
            progress(f'已检查原件 {done}/{len(tasks)} 份 · 正在核对 {s}')
            try:
                prepared=prepare(repo,day,s,targets[s],job,it,merchant,allowed[s],catalog,cancel)
                future=None
                if prepared[2] is None and (it.get('result',{}).get('rows') or 0)>=2000:
                    if not pool:
                        pool=ProcessPoolExecutor(max_workers=2,mp_context=multiprocessing.get_context('spawn'),
                                                 initializer=prepare_pool_worker)
                    future=pool.submit(project,*prepared[-1],None)
                pending.append((s,job,it,prepared,future,None))
            except Cancelled:raise
            except Exception as exc:
                pending.append((s,job,it,None,None,str(exc) or '原件核验失败'))
            if len(pending)>=2:yield take()
        while pending:
            checkpoint(cancel)
            yield take()
    finally:
        if pool:pool.shutdown(wait=True,cancel_futures=True)


def archive_day(ref,store):
    """Reject a snapshot with no usable business day before decoding all its rows."""
    from contextlib import closing
    from scheduled_snapshots import Reference
    from strategy_archives import Saved
    from product_strategy_impact import source_day
    from work_repository import read_connection
    import storage_chunks as chunks
    if not isinstance(ref,(Saved,Reference)):return None
    with closing(read_connection(ref.path)) as db:
        if isinstance(ref,Reference):
            head=db.execute('SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name=?',
                            (ref.run,ref.name)).fetchone()
            if not head or head[0]!=ref.digest:raise ValueError('原任务快照已变化')
            meta=chunks.manifest(head[1])
            if not meta:return None
            tree=meta['tree']
            path=('import_audit',)
        else:
            tree=ref.tree(db)
            path=('results',store,'import_audit')
        try:audit=chunks.Reader(db).select(tree,path)
        except KeyError:return None
        return source_day({'import_audit':audit},store) or ''
