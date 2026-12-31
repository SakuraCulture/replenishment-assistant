"""Batch orchestration around the unchanged single-store business engine."""
from __future__ import annotations
import copy,json,multiprocessing,os,time
from collections import defaultdict,deque
from concurrent.futures import ProcessPoolExecutor,wait,FIRST_COMPLETED
from contextlib import nullcontext
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
import engine
from work_admission import formal
import warehouse_catalog
from version_info import diagnostic
from xlsx_exports import write_sheet,export_batch
from data_contracts import InputBatch,StoreSettings,CalculationResult

class NoReadableSales(ValueError):
    def __init__(self, message, files):
        super().__init__(message)
        self.files = files


def _same_cells(a,b):
    # Strictly sufficient for the historical JSON fingerprint. Python equality
    # alone conflates bool/int/float and +/-0. Fallback handles those and dates.
    if a!=b:
        return False
    for k,v in a.items():
        t=type(v)
        if t is not type(b[k]) or t not in (str,int,float,bool,type(None)):
            return False
        if t is float and v==0:
            return False
    return True


def intake(paths,products,progress=lambda s:None,cancel=None,*,checked=None,frozen_master=None,scheduled_scalars=False):
    choices=getattr(paths,'choices',{})
    paths=list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
    catalogs=(products if checked is not None else copy.deepcopy(products)) if isinstance(products,dict) else None
    if catalogs:
        for wh,catalog in catalogs.items():
            warehouse_catalog.validate(catalog)
            if wh!=catalog['warehouse']:raise ValueError('仓资料标签不一致')
    elif catalogs is not None and not catalogs:raise ValueError('请先导入河北仓或山东仓资料')
    products=str(Path(products).resolve()) if catalogs is None else None
    if not paths:raise ValueError('请至少添加一个补货建议文件。')
    if products in paths:raise ValueError('商品资料不能同时作为补货建议。')
    product_hash=frozen_master['hashes'][products] if frozen_master else engine.adapter.digest(Path(products)) if products else None
    product_snapshot=frozen_master.get('products_snapshot') if frozen_master else None
    if products and not frozen_master:
        product_sheet,_=engine.sheet_name(products,'products')
        product_snapshot,_=engine.adapter.read_table(products,product_sheet,['商品编码','基本售价','分类','出库箱规'])
    hashes={products:product_hash} if products else {}
    from file_intake import checked_files
    if checked is None and choices:
        from operating_data.readers import files as version_files
        checked=version_files(paths,progress,cancel,choices)
    pair=any(x.get('mode')=='shadow' for x in choices.values()) or (
        isinstance(checked,(list,tuple)) and any(r.get('_shadow') for r in checked))
    if pair:
        checked=list(checked)
    if checked is None:checked=checked_files(paths,progress,cancel)
    grouped=group_sales(checked,hashes,scheduled_scalars)
    if products and not frozen_master and engine.adapter.digest(Path(products))!=product_hash:raise ValueError('商品资料读取期间发生变化，请重试。')
    value=dict(grouped,products=products,products_snapshot=product_snapshot,catalogs=catalogs)
    if pair:
        from operating_data.parallel import pair_intake
        return pair_intake(value,checked,catalogs or products,progress,cancel,frozen_master)
    return value

def group_sales(checked,hashes,scheduled_scalars):
    groups=defaultdict(list);files=[];stores={};headers=[]
    for item in checked:
        report=item['report'];files.append(report)
        if report['error']:continue
        path=report['path'];staged=item['staged'];names=item['names']
        for key,record in staged:groups[key].append(record)
        stores.update({k:v for k,v in names.items() if k not in stores})
        for h in item['headers']:
            if h not in headers:headers.append(h)
        hashes[path]=item['hash']
    if not groups:raise NoReadableSales('没有可读取的补货建议：\n'+'\n'.join(Path(f['path']).name+'：'+f['error'] for f in files),files)
    duplicates=0;conflicts=[];selected=[]
    trace={r['path']:r for r in files if r.get('operating')}
    if trace:
        from operating_data.compare import MergeLog
        log=MergeLog(trace)
    for (store,sku),records in groups.items():
        if scheduled_scalars:
            first=records[0]
            if len(records)==1 or all(_same_cells(first['values'],other['values']) for other in records[1:]):
                selected.append(first)
                if trace:
                    for other in records[1:]:log.merged(other,first)
                duplicates+=len(records)-1
                continue
        variants=[];seen={}
        for rec in records:
            fingerprint=json.dumps({k:v for k,v in rec['values'].items() if v is not None},sort_keys=True,ensure_ascii=False,default=str)
            if fingerprint in seen:
                if trace:
                    log.merged(rec,seen[fingerprint])
                duplicates+=1;continue
            seen[fingerprint]=rec;variants.append(rec)
        if len(variants)==1:selected.append(variants[0])
        else:conflicts.append({'id':len(conflicts),'store':store,'sku':sku,'variants':variants,'choice':None})
    if trace:
        log.check(selected,conflicts)
    return dict(files=files,stores=stores,headers=headers,hashes=hashes,
                selected=selected,conflicts=conflicts,duplicates=duplicates)


def prepare(data,progress=lambda s:None,cancel=None,*,catalog_tables=None,scheduled_scalars=False):
    """Project deduplicated records through the exact historical XLSX cell boundary."""
    versions={}
    if any(r.get('operating') for r in data.get('files',())):
        from operating_data.readers import version_files
        versions=version_files(data)
    for p,h in data['hashes'].items():
        if not data.get('frozen') and p not in versions and engine.adapter.digest(Path(p))!=h:raise ValueError('源文件已变化，请重新检查：'+Path(p).name)
    records=list(data['selected']);blocked=defaultdict(int)
    for c in data['conflicts']:
        if c['choice'] is None:blocked[c['store']]+=1
        else:records.append(c['variants'][c['choice']])
    if not records:raise ValueError('所有记录均有冲突，请先选择保留记录。')
    from table_records import bridge_table
    sales_table=bridge_table(data['headers'],(r['values'] for r in records),'补货建议',checkpoint=lambda:engine.checkpoint(cancel),cache_scalars=scheduled_scalars)
    from source_binding import bindings,restore
    origins=bindings(sales_table,records,data['headers'])
    if data.get('catalogs'):
        loaded=warehouse_catalog.prepare_records(sales_table,data['catalogs'],progress,cancel,tables=catalog_tables)
    else:
        products=data['products']
        if data.get('frozen'):
            raw=data.get('products_snapshot')
            if not raw:raise ValueError('旧作业没有商品资料快照，请重新选择原资料')
            heads=[k for k in raw[0] if k!='_row']
            product_table=bridge_table(heads,raw,'商品资料',header_text=True)
            from source_binding import master_bindings,restore_master
            master_origins=master_bindings(product_table,raw)
            products='memory:master.xlsx'
        else:
            ps,_=engine.sheet_name(products,'products')
            product_table=engine.adapter.read_table(products,ps,['商品编码','分类','基本售价','出库箱规'])
        loaded=engine.load_records(sales_table,product_table,sales_ref='memory:batch.xlsx',product_ref=str(products),progress=progress,cancel=cancel)
        if data.get('frozen'):
            for d,m in loaded['normalized']:
                if m.get('product_row'):m['product_row']=restore_master(master_origins,d['E'],m['product_row'])
    # Bind provenance before conversion, rather than interpreting a bridge row as
    # a list offset after conversion. Validate identity on every returned row.
    for pairs in [loaded['normalized'],*loaded.get('warehouse_rows',{}).values()]:
        for d,m in pairs:
            r=restore(origins,d,m)
            m.update(export_row=r['row'],export_file=r['path'],export_sheet=r['sheet'])
    loaded.update(hashes=dict(data['hashes']),sales=[f['path'] for f in data['files'] if not f['error']],stores=dict(data['stores']),blocked=dict(blocked),intake=data)
    for wh,c in loaded.get('catalogs',{}).items():loaded['hashes'][wh+'资料快照 '+c['source_path']+' #'+c['revision']]=c['source_sha256']
    for p,h in data['hashes'].items():
        if not data.get('frozen') and p not in versions and engine.adapter.digest(Path(p))!=h:raise ValueError('读取期间源文件变化，请重新检查：'+Path(p).name)
    if hasattr(data,'secondary'):
        from operating_data.parallel import pair_prepared
        return pair_prepared(data,loaded,progress,cancel,catalog_tables)
    return loaded

def load(paths,products,progress=lambda s:None,cancel=None,*,use='daily'):
    repository=products if isinstance(products,warehouse_catalog.Repository) else None
    if repository is not None:
        products,versions=repository.snapshots()
        if any(c.get('operating') for c in products.values()):
            from operating_data.warehouses import published
            products=published(repository.folder,products,use,progress,cancel)
        if use=='daily' and getattr(paths,'choices',{}):
            from manual_reads import preview
            loaded=preview(paths,products,repository.folder,progress,cancel)
            if loaded is not None:
                if any(repository.current_digest(wh)!=version for wh,version in versions.items()):
                    raise ValueError('检查期间当前仓资料已刷新，请重新检查文件')
                loaded['warehouse_catalog_versions']=versions
                return loaded
            progress('来源需要整体核对，按原方式检查全部资料')
    data=intake(paths,products,progress,cancel)
    # UI must be able to resolve a dataset consisting entirely of conflicts.
    if not data['selected'] and data['conflicts']:
        loaded={'intake':data,'stores':data['stores'],'normalized':[],'blocked':{s:1 for s in data['stores']},'warehouses':[],'config':engine.config(),'hashes':data['hashes'],'catalogs':{w:warehouse_catalog.metadata(c) for w,c in (data.get('catalogs') or {}).items()}}
    else:loaded=prepare(data,progress,cancel)
    if repository is not None:
        if any(repository.current_digest(wh)!=version for wh,version in versions.items()):
            raise ValueError('检查期间当前仓资料已刷新，请重新检查文件')
        loaded['warehouse_catalog_versions']=versions
    return loaded

def calculate_store(loaded:InputBatch,store:str,settings:StoreSettings,profile,progress=lambda _:None,cancel=None,*,_trial_rows_only=False) -> CalculationResult:
    # A trial consumes only the verified final rows. Never make a signable daily result from this view.
    if '_operating_shadow' in loaded and not _trial_rows_only:
        from operating_data.parallel import calculate
        return calculate(loaded,store,settings,profile,progress,cancel)
    trial={'_trial_rows_only':True} if _trial_rows_only else {}
    engine.checkpoint(cancel)
    from prep_timing import core
    core()
    started=time.time()
    if loaded.get('catalogs'):
        loaded = warehouse_catalog.route_store(loaded, store, settings.get('supply_route'), settings.get('supply_exceptions'))
    elif settings.get('supply_exceptions') is not None:
        from supply_exceptions import checked
        rules = checked(store, settings['supply_exceptions'])
        if any(d['B'] == store and d['E'] in rules for d, m in loaded['normalized']):
            raise ValueError('命中分仓禁供，缺少本批供货仓依据，请核对仓资料')
    if settings.get('parameter_config'):
        import parameter_schema
        loaded=parameter_schema.apply(loaded,settings['parameter_config'])
    if settings.get('admission'):
        import admission
        loaded=admission.apply(loaded,store,settings['admission'],**trial)
    day=settings.get('warehouse_new_day') or (settings.get('admission') or {}).get('day')
    if any(p.get('managed') for rows in (settings.get('product_holding') or {}).get('items',{}).values() for p in rows):
        settings=dict(settings,product_holding=copy.deepcopy(settings['product_holding']))
    result=engine.run_calculation(loaded,store,settings['warehouses'],settings['exception'],settings['budget'],profile,
        progress,cancel,monthly_first_fill=settings.get('monthly_first_fill'),warehouse_new_day=day,
        holiday_scenes=settings.get('holiday_scenes'),holding_policies=settings.get('product_holding'),**trial)
    if loaded.get('catalogs'):result.update(catalogs=loaded['catalogs'],supply_route=loaded['supply_route'])
    result['version']=diagnostic();result['task']={'pid':os.getpid(),'started':started,'finished':time.time()}
    core()
    result['effective_settings']=copy.deepcopy(settings)
    if settings.get('daily_policies'):
        from daily_policy import apply
        apply(result,cancel,**trial)
    if settings.get('product_holding'):
        from product_holding import apply as apply_holding
        apply_holding(result, cancel,**trial)
    if _trial_rows_only:
        return {'rows':result['rows']}
    result['import_audit']=loaded.get('import_audit',{})
    return result

def pool_failure(error, log_prefix):
    from diagnostics import failure
    diagnostic_message=failure(error,stage='门店计算进程池')
    if log_prefix is None:return diagnostic_message
    logs=[];memory_error=False
    for file in sorted(log_prefix.parent.glob(log_prefix.name+'-*.log')):
        try:
            with file.open('rb') as stream:
                size=stream.seek(0,os.SEEK_END);stream.seek(max(0,size-4096))
                memory_error|=any(line.strip().split(b':',1)[0]==b'MemoryError' for line in stream.read().splitlines())
            logs.append(str(file))
        except OSError:continue
    if memory_error:diagnostic_message='后台计算进程内存不足（MemoryError）。'+diagnostic_message
    if logs:diagnostic_message+='\n子进程原始异常：'+'；'.join(logs)
    return diagnostic_message


def calculation_inputs(loaded,jobs,borrow_input):
    keys=('config','stores','hashes','catalogs','blocked','import_audit','supply_route')
    common=copy.deepcopy({k:loaded[k] for k in keys if k in loaded})
    data=loaded.get('intake')
    if data:common['import_audit']={'files':data['files'],'identical_duplicates':data['duplicates'],'conflicts':[{'store':c['store'],'sku':c['sku'],'choice':c['choice'],'sources':[{'file':v['path'],'sheet':v['sheet'],'row':v['row']} for v in c['variants']]} for c in data['conflicts']]}
    stores={store:{'normalized':[]} for store in jobs}
    warehouses=loaded.get('warehouse_rows')
    if warehouses:
        for store in stores.values():store['warehouse_rows']={w:[] for w in warehouses}
    from scheduled_snapshots import Rows
    normalized=loaded['normalized']
    for pair in normalized.for_stores(jobs) if isinstance(normalized,Rows) else normalized:
        store=stores.get(pair[0]['B'])
        if store is not None:store['normalized'].append(pair)
    if warehouses:
        for warehouse,rows in warehouses.items():
            for pair in rows.for_stores(jobs) if isinstance(rows,Rows) else rows:
                store=stores.get(pair[0]['B'])
                if store is not None:store['warehouse_rows'][warehouse].append(pair)
    # The workbench holds its adopted input for the whole batch and replaces it
    # when new input is adopted. Borrow rows until spawn serializes each store.
    if hasattr(loaded,'secondary'):
        from operating_data.parallel import pair_stores
        pair_stores(loaded,jobs,stores)
    return common,stores if borrow_input else copy.deepcopy(stores)


def estimated_worker_bytes(store):
    if '_pinned_input' in store:
        return 128*1024**2+store['_pinned_input'].rows*96*1024
    rows=max(len(store['normalized']),max((len(r) for r in store.get('warehouse_rows',{}).values()),default=0))
    # Includes the spawned interpreter and private normalized/model/result rows.
    return (128*1024**2+rows*96*1024)*(2 if '_operating_shadow' in store else 1)


@formal
def run(loaded,jobs,profile,max_workers=2,notify=lambda s,state,result,error:None,cancel=None,*,
        borrow_input=False,input_for=None,retain_results=True,system=None,journal=None):
    """Submit only available slots: stop never starts queued stores; running stores finish."""
    if not 1<=max_workers<=4:raise ValueError('并发门店数必须为1至4。')
    from application_runtime import current
    from worker_diagnostics import prepare_pool_worker
    from performance_counters import Counters
    from performance_log import begin
    from uuid import uuid4
    from manual_reads import Inputs,deferred
    if input_for is None and deferred(loaded):
        from prep_timing import Trace
        from data_location import root
        trace=journal.timing if journal else Trace(root(),1,jobs)
        input_for=Inputs(loaded,jobs,cancel,trace,max_workers,journal)
    if input_for is None:
        if journal:
            for code in jobs:journal.timing.event(code,'prepare_start')
        with begin('calculation.prepare_input'):
            common,store_inputs=calculation_inputs(loaded,jobs,borrow_input)
    else:
        common,store_inputs={},{}
    runtime=current()
    prefix=runtime.folder/'worker-errors'/('calculation-'+uuid4().hex) if runtime is not None else None
    system=system or Counters().system
    trace=getattr(input_for,'timing',None) or getattr(journal,'timing',None)
    pending=deque(jobs.items());active={};out={};pool_error=None;waiting=None
    def resources():
        try:
            return system() or {}
        except OSError:
            # Counters can become unavailable during a run. Disable private read-ahead.
            return {}
    def wait_for_budget(store,why):
        nonlocal waiting
        state=(store,why)
        if waiting!=state:
            waiting=state
            notify(store,'等待内存' if input_for is not None else '排队中',None,why+'，恢复后自动继续')
    def fail_pool(exc):
        nonlocal pool_error
        if pool_error is None:pool_error=pool_failure(exc,prefix)
        return pool_error
    mode=getattr(input_for,'dispatch_mode','original')
    from scheduled_reads import Window,init_reader_pool
    # A single-lane manual read uses the one existing worker and never
    # reserves a second slot. Scheduled one-lane and compatibility paths
    # retain their original input and recovery protocols.
    reader_pool=(max_workers>1 and mode=='dual') or (max_workers==1 and mode=='single')
    drain=reader_pool or bool(getattr(input_for,'pinned',None))
    receipts={}
    ctx=multiprocessing.get_context('spawn')
    signal=ctx.Event() if reader_pool else None
    catalogs=getattr(input_for,'pool_catalogs',None)
    init=(init_reader_pool,(prefix,signal,catalogs)) if reader_pool else (prepare_pool_worker,(prefix,))
    from prep_budget import Capacity,DispatchWindow
    dispatch=DispatchWindow(max_workers,input_for,jobs)
    with Capacity(resources,input_for,active,trace) as capacity, ProcessPoolExecutor(max_workers=max_workers,mp_context=ctx,initializer=init[0],initargs=init[1]) as pool, (
            Window(input_for,pool,signal,max_workers,capacity) if reader_pool else nullcontext()) as window:
        def collect(done):
            while done:
                future=done.pop()
                store=active.pop(future)
                try:
                    result=trace.result(store,future) if trace else future.result()
                except BrokenProcessPool as exc:
                    if retain_results:out[store]=None
                    notify(store,'计算失败',None,fail_pool(exc))
                except Exception as exc:
                    from diagnostics import failure
                    if retain_results:out[store]=None
                    notify(store,'计算失败',None,failure(exc,stage='门店计算',store=store))
                else:
                    from prep_payload import Encoded
                    if isinstance(result,Encoded):
                        if not hasattr(input_for,'encoded'):
                            raise ValueError('计算归档没有原任务归属')
                        input_for.encoded[store]=result.checked(store,receipts.pop(future))
                        result=result.value
                    notify(store,'已完成',result,'')
                    if retain_results:out[store]=result
                    del result
                capacity.done(store)
                del future

        def drain_completed():
            while done:=[f for f in active if f.done()]:
                collect(list(reversed(done)))

        def service():
            drain_completed()
            if pool_error:raise RuntimeError(pool_error)
        def prepare_one(store):
            if window:
                return window.prepare(pending,active,service)
            return input_for(store)

        def fill():
            nonlocal waiting
            if pool_error or cancel and cancel.is_set():waiting=None;return
            if not pending or len(active)>=dispatch.lanes:
                waiting=None
                return
            while pending and len(active)<dispatch.lanes and not (cancel and cancel.is_set()):
                store,settings=pending[0]
                if drain:
                    drain_completed()
                    if pool_error or not input_for.valid(store):return
                if input_for is not None and store not in store_inputs:
                    if reason:=capacity.admit(store):
                        wait_for_budget(store,reason)
                        return
                    with begin('calculation.prepare_store'):
                        try:store_inputs[store]=prepare_one(store)
                        except Exception:
                            if trace:trace.event(store,'failed',code='input')
                            # A stopped read must not discard work already dispatched.
                            if drain:
                                while active:
                                    finished,_=wait(active,return_when=FIRST_COMPLETED)
                                    collect(finished)
                            raise
                    if drain:
                        drain_completed()
                        if pool_error or cancel and cancel.is_set() or not input_for.valid(store):return
                one=store_inputs[store]
                if window:
                    dispatch.observed(store,one)
                    if window.workers!=dispatch.lanes:
                        window.workers=dispatch.lanes
                        window.level(store,active)
                if (one.get('blocked') or common.get('blocked',{})).get(store):
                    waiting=None
                    pending.popleft();store_inputs.pop(store);notify(store,'计算失败',None,'存在重复冲突，请先处理')
                    if retain_results:out[store]=None
                    capacity.done(store)
                    continue
                required=estimated_worker_bytes(store_inputs[store])
                if reason:=capacity.admit(store,required):
                    wait_for_budget(store,reason)
                    return
                if drain and (cancel and cancel.is_set() or not input_for.valid(store)):return
                waiting=None;pending.popleft();one={**common,**store_inputs.pop(store)}
                # Only owners persisting the entire worker pack can consume
                # a review projection. Ordinary callers keep the full result.
                if (journal is not None and not retain_results and journal.compact
                        and '_pinned_input' in one):
                    one['_manual_focus'] = journal.payload.get('new_focus')
                elif (not retain_results and hasattr(input_for,'scheduled_focus')
                        and '_pinned_input' in one):
                    one['_scheduled_focus']=input_for.scheduled_focus
                notify(store,'计算中',None,'')
                try:
                    args=(one,store,copy.deepcopy(settings),profile if input_for is not None else copy.deepcopy(profile))
                    if drain and (cancel and cancel.is_set() or not input_for.valid(store)):
                        notify(store,'已停止',None,'未启动，可重新计算');return
                    future=trace.submit(pool,calculate_store,store,*args) if trace else pool.submit(calculate_store,*args)
                except BrokenProcessPool as exc:
                    if retain_results:out[store]=None
                    notify(store,'计算失败',None,fail_pool(exc));return
                active[future]=store
                if ref:=one.get("_pinned_input"):
                    receipts[future]=ref.identity
                # The executor now owns the inputs. Don't pin them, or a previous
                # collected result, throughout the next read and normalization.
                del args,one,future
        fill()
        while active or waiting is not None:
            if not active:
                if cancel:cancel.wait(.2)
                else:time.sleep(.2)
                fill();continue
            done,_=wait(active,timeout=.2,return_when=FIRST_COMPLETED)
            collect(done)
            fill()
        for store,_ in pending:notify(store,'已停止',None,('进程池已退出，' if pool_error else '')+'未启动，可重新计算')
    return out
