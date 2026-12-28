"""A bounded, resumable orchestration layer over the existing business services."""
import copy
import sqlite3
import threading
import time
from pathlib import Path
from contextlib import closing
import batch_service
import work_repository as wr
import scheduled_replenishment as sr
import priority_list
from runtime_support import Cancelled, checkpoint
import scheduled_snapshots as snapshots


def freeze(folder, schedule, day):
    """Read persisted business defaults, never the active window's temporary values."""
    import replenishment_plans as plans
    import warehouse_catalog, parameter_maintenance as pm
    import store_parameter_import as spi
    import admission, new_product_focus
    from new_product_sources import DYNAMIC, STATIC, RULE
    from new_products import calculation_settings
    from workbench_actions import plan_record, record_settings
    work=wr.Repository(folder);path=work.path
    from parameter_presets import freeze as freeze_parameters,snapshot as parameter_snapshot
    parameter_data=parameter_snapshot(work)
    plan=schedule.get('_dispatch',{}).get('preset') or next(
        (p for p in parameter_data['plans'] if p['id']==schedule['plan_id']),None)
    if plan is None:raise ValueError('补货预案已删除，请重新选择')
    plan=freeze_parameters(plan,work,data=parameter_data)
    if schedule.get('observation_scope'):
        require_arranged_stores({'plan':plan},{k:v for k,v in schedule.items() if k!='observation_scope'})
        selected=set(schedule['observation_scope'])
        plan={**plan,'stores':[item for item in plan['stores'] if item['code'] in selected]}
    mapping=plan.get('_plan_mapping') or pm.mapping_snapshot(path)
    if mapping['conflict']:raise ValueError('全局分类映射待核对，请在参数设置保存后再试')
    priority=priority_list.Repository(folder);master=warehouse_catalog.Repository(folder)
    defaults=parameter_data['stores'];routes=master.routes();profile=priority_list.catalog_profile({});budgets=priority.budgets()
    # Only route names are needed before fresh catalogs arrive. Do not parse/copy
    # both full previous masters just to validate membership in the warehouse list.
    from app_defaults import WAREHOUSES
    catalogs=dict.fromkeys(WAREHOUSES);records={};settings={};warehouses=[]
    with closing(sqlite3.connect(path)) as db:
        db.execute('BEGIN')
        for item in plan['stores']:
            s=item['code'];record=copy.deepcopy(defaults.get(s))
            if record is None:
                record=spi.base();record['ui'].update(routes.get(s,{}))
                if s in budgets:record['ui'].update(mode=2 if budgets[s]['enabled'] else 1,amount=str(budgets[s]['amount']))
            record=plan_record(plan,record,mapping,s);records[s]=record
            try:
                settings[s]=record_settings(record,profile,catalogs,admission.snapshot(path,s,db=db,day=day))
            except ValueError as exc:raise ValueError(item['name']+'（'+s+'）：'+str(exc)) from exc
            for w in (record['ui'].get('primary'),record['ui'].get('secondary')):
                if w and w not in warehouses:warehouses.append(w)
    if not warehouses:raise ValueError('预案门店尚未设置供货仓')
    modes = schedule.get('new_product_modes', {})
    monthly_focus = None
    if any(modes.get(warehouse) != DYNAMIC for warehouse in warehouses):
        monthly_focus = new_product_focus.Repository(folder).load()
    static_warehouses = [warehouse for warehouse in warehouses if modes.get(warehouse) == STATIC]
    if static_warehouses and monthly_focus is None:
        raise ValueError('、'.join(static_warehouses) + '采用静态清单，请先在「准备数据」确认运营静态清单或确认空清单')
    settings = {store: calculation_settings(values, monthly_focus, day) for store, values in settings.items()}
    from policy_progress import attach
    attach(path,settings,day)
    from version_info import MODEL_VERSION, VERSION
    from deletion_barrier import read_epochs
    generations=read_epochs(path,day,records)
    from deletion_barrier import read_warehouse_epochs
    from app_defaults import WAREHOUSES
    warehouse_generations=read_warehouse_epochs(path,day,{s:WAREHOUSES for s in records})
    return {'new_product_source_rule':RULE,**({'new_product_modes':dict(modes)} if modes else {}),
            'deletion_generations':generations,'warehouse_deletion_generations':warehouse_generations,'plan':plan,'records':records,'jobs':settings,'profile':profile,'new_focus':monthly_focus,'mapping':mapping,
            'warehouses':warehouses,'catalog_digests':{w:master.current_digest(w) for w in warehouses},
            'day':day,'model_version':MODEL_VERSION,'app_version':VERSION,'workers':schedule['workers']}


def check_signature(frozen):
    # Legacy seal for arrangements that did not retain their store scope.
    value=copy.deepcopy(frozen)
    for k in ('day','catalog_digests','app_version','new_product_source_rule'):value.pop(k,None)
    for job in value['jobs'].values():
        job['admission'].pop('day',None)
        job.pop('warehouse_new_day',None)
        job.pop('daily_policies',None)
        job.pop('holiday_scenes',None)
        job.pop('product_holding', None)
        job.pop('supply_exceptions', None)
        if job.get('monthly_first_fill'):job['monthly_first_fill'].pop('day',None)
    return sr.signature(value)


def matches_check_signature(frozen, expected, folder):
    if check_signature(frozen)==expected:
        return True
    # Older schedules included the global list in the setup seal. Verify
    # that original seal, then calculate new runs from their own warehouse facts.
    try:
        previous=priority_list.Repository(folder).profile(create_default=False)
    except (OSError, ValueError):
        return False
    return check_signature({**frozen,'profile':previous})==expected


def require_arranged_stores(frozen, schedule):
    current = {item['code'] for item in frozen['plan']['stores']}
    approved = {item['code'] for item in schedule.get('stores', [])}
    if schedule.get('observation_scope') and current==set(schedule['observation_scope']):
        if current<=approved:return
        raise ValueError('跨日续作超出原安排门店范围')
    if current != approved:
        raise ValueError('补货预案的门店范围已变化，请编辑安排，确认门店后保存')


def adopted_catalogs(repo,rid,warehouses):
    from warehouse_catalog import validate
    previous=repo.value(rid,'catalogs',{})
    receipts=repo.get(rid).get('catalog_adoptions',{})
    catalogs={}
    for wh in warehouses:
        catalog=repo.value(rid,'catalog:'+wh)
        legacy=previous.get(wh)
        if catalog and legacy and catalog!=legacy:raise wr.Conflict(wh+'原任务仓资料留存互相冲突，请核对原件')
        catalog=catalog or legacy
        if not catalog:
            if wh in receipts:raise wr.Conflict(wh+'缺少原采用快照，请核对原任务')
            continue
        validate(catalog)
        if catalog['warehouse']!=wh or wh in receipts and any(
                catalog[key]!=receipts[wh].get(key) for key in ('revision','source_sha256')):
            raise wr.Conflict(wh+'仓资料与原采用回执不符，请核对原任务')
        catalogs[wh]=catalog
    if any(c.get('operating') for c in catalogs.values()):
        from operating_data.warehouses import published
        catalogs=published(repo.path.parent,catalogs,'scheduled',lambda _:None,None,continuing=True)
    return catalogs


def source_bound_jobs(repo, rid, jobs, bindings):
    """Restore the source list actually adopted when each store first entered calculation."""
    contexts = {}
    for key in set(bindings.values()):
        context = repo.value(rid, key)
        if context is None:
            raise wr.Conflict('原定时任务缺少冻结的新品清单，请核对原作业')
        contexts[key] = context
    return {store: {**settings, 'monthly_first_fill': contexts[bindings[store]]} if store in bindings else settings
            for store, settings in jobs.items()}


def _quiet(_):
    pass


def _normalize(code,paths,catalogs,tables,checked,cancel,progress,fast,grouped=None):
    # Keep all catalog and adapter operations on the owner thread.
    if grouped is None:
        intake=batch_service.intake(paths,catalogs,progress=progress,cancel=cancel,checked=checked,scheduled_scalars=fast)
    else:
        import warehouse_catalog
        for wh,catalog in catalogs.items():
            warehouse_catalog.validate(catalog)
            if wh!=catalog['warehouse']:raise ValueError('仓资料标签不一致')
        intake=dict(grouped,products=None,products_snapshot=None,catalogs=catalogs)
    # Source identity has been checked around the read and archived by hash.
    intake['frozen']=True
    if not intake['selected'] and intake['conflicts']:
        from warehouse_catalog import metadata
        loaded={'intake':intake,'stores':intake['stores'],'normalized':[],
                'blocked':{code:len(intake['conflicts'])},'warehouses':list(catalogs),
                'config':batch_service.engine.config(),'hashes':intake['hashes'],
                'catalogs':{w:metadata(c) for w,c in catalogs.items()}}
    else:
        loaded=batch_service.prepare(intake,cancel=cancel,catalog_tables=tables,scheduled_scalars=fast)
    return loaded


class PendingInputs:
    timing = None
    dispatch_mode = 'original'
    bounded_input = False

    def valid(self, code):
        r = self.runner
        checkpoint(r.cancel)
        state = r.repo.get(r.rid)
        if state['epoch'] != r.epoch:
            raise wr.Conflict('原执行已退出，未派发后续门店')
        if state['state'] != 'RUNNING' or state.get('control'):
            r.cancel.set()
            return False
        if code not in sr.retryable_codes(state):
            raise wr.Conflict('门店已办结，未重复派发')
        return True


    def mark(self,store,stage,**kwargs):
        if self.timing:self.timing.event(store,stage,**kwargs)

    def __init__(self, runner, manifest, catalogs, allowed):
        from warehouse_catalog import product_table
        self.runner, self.catalogs = runner, catalogs
        self.pool_catalogs=catalogs
        self.encoded={}
        self.files, self.scopes, self.hashes = {}, {}, {}
        self.choices={}
        if any(f.get('operating') for f in manifest['files']):
            from operating_data.readers import paths_for
            self.choices=paths_for(manifest,use='scheduled').choices
        for item in manifest['files']:
            code, path, digest = item['warehouse_code'], item['file'], item['sha256']
            if code not in allowed or self.hashes.setdefault(path, digest)!=digest:
                raise ValueError('已验收原文件的门店范围或校验值冲突')
            self.files.setdefault(code, {})[path]=digest
            self.scopes.setdefault(path, set()).add(code)
        self.tables = {wh: product_table(wh, catalog) for wh, catalog in catalogs.items()}
        self.sizes={}
        for item in manifest['files']:
            store=item['warehouse_code']
            rows=item.get('rows')
            if type(rows) is not int or rows<=0 or type(item.get('columns')) is not int or not 1<=item['columns']<=64:
                self.sizes[store]=0
            elif self.sizes.get(store,1):
                self.sizes[store]=self.sizes.get(store,0)+rows
        self.dimensions={f['file']:(f.get('rows'),f.get('columns')) for f in manifest['files']}
        self.repeated={f['warehouse_code'] for f in manifest['files']
                       if len(self.dimensions)!=len(manifest['files']) and
                       sum(item['file']==f['file'] for item in manifest['files'])>1}
        self.fast={}
        self.pinned={}
        self.effective_sizes={}
        self.archived = set()
        self.digests = runner.repo.digests(runner.rid)

    def configure(self,workers,jobs):
        from prep_policy import enabled,independent
        if workers<=1 or not enabled(self.runner.repo.path,'scheduled'):
            return
        heads={s['code']:s.get('input') or {} for s in self.runner.repo.get(self.runner.rid)['stores']}
        for code in jobs:
            if 'input:'+code in self.digests:
                self.bounded_input=True
                head=heads.get(code,{})
                n=head.get('rows')
                # Resume an independently frozen input without sending it through
                # the parent and process queue. Use the original path for legacy,
                # shared or ambiguous files, oversized and conflicted inputs.
                if (code not in self.repeated and self.files.get(code) and
                        type(n) is int and 1<=n<=self.sizes.get(code,0)<=20000 and
                        head.get('source_hashes')==self.files[code] and
                        not head.get('conflicts') and not head.get('blocked',{}).get(code) and
                        all(self.scopes[p]=={code} for p in self.files[code]) and
                        all(type(k) is int and 0<=k<=n for k in head.get('warehouse_rows',{}).values())):
                    self.pinned[code]=n
                    self.effective_sizes[code]=n
            elif code not in self.repeated and self.sizes.get(code):
                n=independent(self.runner.repo.path.parent,code,self.files.get(code),
                              self.scopes,self.choices,'scheduled',dimensions=self.dimensions,
                              effective=self.effective_sizes)
                if n and n==self.sizes[code]:
                    self.fast[code]=n
        if self.fast:
            self.dispatch_mode='dual'

    def prepare_bytes(self,code):
        if 'input:'+code in self.digests:
            return 0
        rows=self.fast.get(code,0)
        if not 0 < rows <= 20000:
            return 0
        # Measured 283 MB at 15k x 54. Include additional live structures and 20% margin.
        return ((128*1024**2 + rows*24*1024)*6+4)//5

    def description(self,code):
        import json
        from scheduled_reads import Request
        sources=[]
        if not self.prepare_bytes(code):return None
        for path,digest in self.files[code].items():
            if len(self.scopes[path])!=1:return None
            choice=self.choices.get(path)
            if not choice or choice['mode']!='active':return None
            sources.append((path,digest,frozenset(self.scopes[path]),json.dumps(choice) if choice else None))
        return Request(code,str(self.runner.repo.path.parent),tuple(sources),
                       effective=self.effective_sizes.get(code))

    def __call__(self, code, *, grouped=None):
        fast=grouped is not None
        from file_intake import check_file
        from operating_data.readers import checked as check_version,retain
        from performance_log import begin
        r=self.runner
        name='input:'+code
        if grouped is None:self.mark(code,'prepare_start')
        from prep_payload import Projected,Pinned
        if isinstance(grouped,Projected):
            head=grouped.head
            if (grouped.store!=code or head['source_hashes']!=self.files[code] or
                    len(head['files'])!=len(self.files[code])):
                raise ValueError('定时门店准备与原采集不符')
            for report,(path,digest) in zip(head['files'],self.files[code].items(),strict=True):
                if report.get('path')!=path or report.get('operating')!=self.choices.get(path):
                    raise ValueError('定时门店原件或版本不符')
                if (path,digest) not in self.archived:
                    retain(r.repo.path,path,digest,report,r.progress,r.cancel)
                    self.archived.add((path,digest))
            self.mark(code,'read_done',code='active')
            self.mark(code,'normalize_done')
            if not self.valid(code):raise Cancelled('原任务已停止')
            from prep_timing import _writer
            token=_writer.set((self.timing,code,'input') if self.timing else None)
            try:r.repo.save_value(r.rid,name,grouped.evidence,r.epoch,input_head=head,encoded=grouped.packed)
            finally:_writer.reset(token)
            self.mark(code,'input_saved')
            self.mark(code,'ready',rows=head['rows'])
            return dict(blocked=head['blocked'],_pinned_input=Pinned(r.repo.path,r.rid,code,
                        grouped.packed.digest,head['rows'],None))
        if name in self.digests:
            if code in self.pinned:
                if not self.valid(code):raise Cancelled('原任务已停止')
                n=self.pinned[code]
                self.mark(code,'ready',rows=n,code='snapshot')
                return dict(_pinned_input=Pinned(r.repo.path,r.rid,code,self.digests[name],n,None,self.files[code]))
            # Large saved inputs otherwise tie up the interpreter during one
            # monolithic JSON parse. Both readers verify the entire digest.
            options={'bounded':True} if self.bounded_input else {}
            loaded=r.repo.value(r.rid,name,expected=self.digests[name],**options)
            self.mark(code,'read_done',code='snapshot')
        else:
            paths=self.files[code]
            checked=[]
            for index,(path,digest) in enumerate(paths.items()):
                checkpoint(r.cancel)
                if grouped is not None:
                    report=grouped['files'][index]
                    if (report['path']!=path or grouped['hashes'][path]!=digest or
                            report.get('operating')!=self.choices.get(path) or
                            set(grouped['stores'])!={code}):
                        raise ValueError('准备返回的原件或门店范围不符')
                    if (path,digest) not in self.archived:
                        retain(r.repo.path,path,digest,report,r.progress,r.cancel)
                        self.archived.add((path,digest))
                    continue
                options=dict(store=code,allowed=frozenset(self.scopes[path]),expected=digest,cancel=r.cancel)
                choice=self.choices.get(path)
                if choice:
                    value=check_version(index,path,sources={path:copy.deepcopy(choice)},root=r.repo.path.parent,**options)
                    if value.get('_shadow_error'):
                        from operating_data.bridge import warn
                        warn(ValueError(value['_shadow_error']),r.progress)
                else:
                    value=check_file(index,path,**options)
                if value['report']['error']:
                    raise ValueError(f'{code} · {Path(path).name}：{value["report"]["error"]}')
                if choice and choice['mode']=='active' and value['report'].get('operating')!=choice:
                    raise ValueError(code+' · 定时门店原经营版本核对失败，请恢复原资料')
                checked.append(value)
                if (path,digest) not in self.archived:
                    retain(r.repo.path,path,digest,value['report'],r.progress,r.cancel)
                    self.archived.add((path,digest))
            modes={self.choices.get(path,{}).get('mode','excel') for path in paths}
            self.mark(code,'read_done',code=next(iter(modes)) if len(modes)==1 else 'mixed')
            loaded=_normalize(code,tuple(paths),self.catalogs,self.tables,checked,r.cancel,
                        _quiet if fast else r.progress,fast,grouped)
            del checked
            if paths and grouped is None:del value
            if fast:
                checkpoint(r.cancel)
                if not self.valid(code):raise Cancelled('原任务已停止')
            self.mark(code,'normalize_done')
            head=snapshots.input_head(loaded)
            loaded['intake']={k:v for k,v in loaded['intake'].items() if k!='catalogs'}
            with begin('calculation.persist_store_input'):
                from prep_timing import _writer
                token=_writer.set((self.timing,code,'input') if self.timing else None)
                try:r.repo.save_value(r.rid,name,loaded,r.epoch,input_head=head)
                finally:_writer.reset(token)
            self.mark(code,'input_saved')
        common,stores=batch_service.calculation_inputs(loaded,{code:None},True)
        self.mark(code,'ready',rows=len(stores[code]['normalized']))
        return {**common,**stores[code]}


class Runner:
    def __init__(self,repo,backend,folder,cancel=None,progress=lambda _:None):
        self.repo,self.backend,self.folder=repo,backend,Path(folder)
        self.cancel=cancel or threading.Event();self.progress=progress
        self.rid=None;self.epoch=None;self.last=''

    def update(self,stage,message,**fields):
        # Store only actual changes, not polling heartbeats.
        key=(stage,str(message))
        if key!=self.last or fields:
            self.repo.change(self.rid,epoch=self.epoch,stage=stage,message=str(message),**fields)
            self.last=key;self.progress(str(message))

    def defer(self,reason,*,code='RESOURCE_WAIT'):
        from scheduled_wait import retry_at
        run=self.repo.get(self.rid)
        if run.get('control'):
            raise Cancelled('已请求安全暂停')
        attempts=run.get('automatic_retry',0)
        now=self.repo.clock()
        next_check=retry_at(now,attempts)
        if code=='WAIT_WRITE_LOCK':
            at=next_check[11:19] if next_check[:10]==now.date().isoformat() else next_check[5:19].replace('T',' ')
            reason=f'本地资料正被占用。已保留原任务，{at} 起自动复查，无需手动重试。'
        self.update('等待条件恢复',str(reason),state='WAITING',wait_code=code,
                    next_check=next_check,automatic_retry=attempts+1)

    def defaults(self,warehouses,day):
        from warehouse_catalog import Repository
        from source_archive import capture
        if self.repo.clock().astimezone(sr.TZ).date().isoformat()!=day:
            raise ValueError('原任务未采用'+ '、'.join(warehouses)+'资料且已跨日，请建立当天任务')
        catalogs,digests=Repository(self.folder).snapshots(warehouses)
        if any(c.get('operating') for c in catalogs.values()):
            from operating_data.warehouses import published
            catalogs=published(self.folder,catalogs,'scheduled',self.progress,self.cancel)
        for wh,catalog in catalogs.items():
            checkpoint(self.cancel)
            if catalog.get('operating'):
                from operating_data.warehouses import retain
                retain(self.repo.path,catalog,self.progress,self.cancel)
            elif Path(catalog['source_path']).is_file():
                capture(self.repo.path,catalog['source_path'],catalog['source_sha256'],self.progress,self.cancel)
            self.repo.save_value(self.rid,'catalog:'+wh,catalog,self.epoch,
                                 adoption={'source':'default','default_digest':digests[wh]})
        return catalogs

    def execute(self,rid,*,prepared=None):
        run=self.repo.claim(rid);self.rid=rid;self.epoch=run['epoch']
        resources=getattr(self.backend,'resources',None)
        try:
            frozen=self.repo.value(rid,'basis')
            if frozen is None:
                schedule = run['schedule']
                if not sr.has_verified_bindings(schedule):
                    raise ValueError('该安排尚未核验门店和仓账号，请从执行安排保存并启用')
                frozen=prepared if prepared and prepared['day']==run['day'] else freeze(self.folder,schedule,run['day'])
                if schedule.get('stores'):
                    require_arranged_stores(frozen, schedule)
                elif not matches_check_signature(frozen, schedule.get('check_signature'), self.folder):
                    raise ValueError('旧安排的门店范围无法核对，请编辑安排，确认门店后保存')
                initial_stores = [{**i,'state':'PENDING','message':'等待处理'} for i in frozen['plan']['stores']]
                self.repo.save_value(rid,'basis',frozen,self.epoch,initial_stores=initial_stores)
            wanted=run.get('retry_codes')
            current=self.repo.get(rid)
            from operating_data.schedules import check,extend
            check(self.repo,current)
            stores=current['stores']
            pending_ack=getattr(self.backend,'needs_catalog_ack',lambda _:False)(current)
            if run.get('recovering_process') and stores and all(s['state']=='READY' for s in stores) and not pending_ack:
                self.update('等待人工核对',f'{len(stores)}/{len(stores)} 家已计算并保存，等待核对',
                            state='COMPLETE',retry_codes=None,retry_id=None,recovering_process=False)
                return
            selected=[s for s in sr.retryable_codes(current) if wanted is None or s in wanted]
            with self.repo.db() as db:
                sr.check_unsigned(db,run['day'],selected)
            from version_info import MODEL_VERSION
            if frozen['model_version']!=MODEL_VERSION:raise ValueError('模型版本变化，原任务仅供查看，请建立新任务')
            checkpoint(self.cancel)
            self.backend.acquire()
            self.update('获取补货建议','按预案门店顺序获取；成功文件留存，失败项单独处理')
            manifest=self.repo.value(rid,'sales')
            actual_day=self.repo.clock().astimezone(sr.TZ).date().isoformat()
            historical=run['day']!=actual_day and run['trigger']=='timer'
            following=None
            if historical and not run['external'].get('ax') and not manifest and selected:
                following=self.repo.followup(rid,selected,self.epoch)
                self.update('已登记实际业务日续作','原任务未发起导出，已沿原计划登记 '+following['id'],state='ENDED')
                return
            if not manifest or not set(selected)<={f['warehouse_code'] for f in manifest['files']}:
                manifest=extend(manifest,self.backend.sales(self, frozen))
                self.repo.save_value(rid,'sales',manifest,self.epoch)
            checkpoint(self.cancel)
            available={f['warehouse_code'] for f in manifest['files']}
            omitted={s['warehouse_code']:s for s in manifest.get('omitted',[])}
            if historical:
                proven=[s for s in selected if (omitted.get(s,{}).get('error') or {}).get('code')=='NEW_DAY_REQUIRED'
                        and not omitted[s].get('task_id')]
                if proven:
                    following=self.repo.followup(rid,proven,self.epoch)
                    for s in proven:self.repo.store_state(rid,s,'TRANSFERRED','本轮未取数 · 已转入实际业务日任务 '+following['id'],self.epoch)
                    selected=[s for s in selected if s not in proven]
            from scheduled_wait import temporary
            waiting={}
            for s in selected:
                if s in available:
                    continue
                failure=omitted.get(s,{})
                error=failure.get('error') or {}
                reason=error.get('message') or '补货建议未取得，请核对原采集任务'
                if failure.get('state')=='PENDING' and not failure.get('task_id') and error.get('code') in (None,'PAUSED','NEW_DAY_REQUIRED'):
                    reason='本轮未取数 · '+reason
                if failure.get('task_id'):
                    reason+=f"（原任务 {failure['task_id']}）"
                if temporary(error.get('code') or '',reason):
                    waiting[s]=reason
                    self.repo.store_state(rid,s,'PENDING',reason,self.epoch)
                else:self.repo.store_state(rid,s,'FAILED',reason,self.epoch)
            selected=[s for s in selected if s in available]
            catalogs=adopted_catalogs(self.repo,rid,frozen['warehouses'])
            missing=[wh for wh in frozen['warehouses'] if wh not in catalogs]
            if selected and missing or pending_ack:
                self.update('更新仓商品资料','正在核对本次任务的仓资料')
                if run['schedule'].get('catalog_source')=='default':
                    catalogs.update(self.defaults(missing,run['day']))
                else:
                    acquired=self.backend.catalogs(self,frozen)
                    if any(wh in catalogs and catalogs[wh]!=data for wh,data in acquired.items()):
                        raise wr.Conflict('新返回仓资料与本次已采用版本不同，请核对原仓项')
                    catalogs.update(acquired)
                checkpoint(self.cancel)
            eligible=[]
            for s in selected:
                missing=[w for w in frozen['jobs'][s]['supply_route'].values() if w and w not in catalogs]
                if not missing:
                    eligible.append(s);continue
                holds=getattr(self.backend,'catalog_waits',{})
                message='仓资料未完成 · '+'、'.join(missing)
                if all(w in holds for w in missing):
                    waiting[s]='、'.join(w+' '+holds[w] for w in missing)
                    self.repo.store_state(rid,s,'PENDING',message,self.epoch)
                else:
                    self.repo.store_state(rid,s,'FAILED',message,self.epoch)
            if eligible:
                workers=frozen['workers']
                if resources:
                    from unattended_resources import configured
                    if configured(self.folder):
                        workers=min(workers,2)
                        if not resources.try_heavy(self,self.repo.path.parent):
                            self.defer('计算等待本地名额、内存和资料卷余量')
                            return
                self.update('检查文件','逐店准备待算门店，保留已验收原件及原行号')
                from operating_data.eligibility import calculation_scope
                from operating_data.schedules import sources
                proofs=sources('sales',manifest)+[
                    c['operating'] for c in catalogs.values() if c.get('operating')]
                calculation_scope(self.repo.path.parent,proofs,eligible,
                                  continuing=bool(current.get('operating')),cancel=self.cancel)
                inputs=PendingInputs(self,manifest,catalogs,frozen['records'])
                inputs.scheduled_focus=frozen.get('new_focus')
                if 'catalogs' not in inputs.digests or missing:
                    self.repo.save_value(rid,'catalogs',catalogs,self.epoch)
                jobs={s:frozen['jobs'][s] for s in eligible}
                if frozen.get('new_product_source_rule'):
                    from new_product_sources import freeze as freeze_sources
                    bindings=self.repo.value(rid,'new-product-store-lists',{})
                    unbound=jobs.keys()-bindings.keys()
                    if unbound:
                        key='new-product-sources:'+','.join(sorted(catalogs))
                        if key not in inputs.digests:
                            sources=freeze_sources(run['day'],frozen.get('new_product_modes',{}),frozen.get('new_focus'),catalogs,
                                                   rule=frozen['new_product_source_rule'])
                            self.repo.save_value(rid,key,sources,self.epoch)
                        bindings.update(dict.fromkeys(unbound,key))
                        self.repo.save_value(rid,'new-product-store-lists',bindings,self.epoch)
                    jobs=source_bound_jobs(self.repo,rid,jobs,bindings)
                from prep_timing import Trace,_writer
                from prep_budget import scheduled_limit
                trace=inputs.timing=Trace(self.repo.path.parent,self.epoch,jobs)
                inputs.configure(workers,jobs)
                limit=scheduled_limit(workers,jobs,inputs,automatic=(current.get('schedule') or {}).get('automatic_lanes'))
                note=''
                if limit<workers:
                    note=('按原始行数保守预留内存，' if any(s not in inputs.effective_sizes for s in jobs)
                          else '按合并后的商品量控制并发，')
                workers=limit
                self.update('计算门店',f'{note}同时计算最多{workers}家；运行中的门店安全完成后暂停')
                trace.event(None,'limit_change',lanes=workers,code=inputs.dispatch_mode)
                for code in jobs:trace.event(code,'eligible')
                persistence=[]
                def notify(s,state,result,error):
                    if result is not None:
                        trace.event(s,'save_start')
                        token=_writer.set((trace,s,'result'))
                        try:
                            from prep_payload import ScheduledView
                            review=None if isinstance(result,ScheduledView) else snapshots.projection(result,frozen.get('new_focus'))
                            self.repo.save_value(rid,'result:'+s,result,self.epoch,store=s,review=review,
                                                 **({'encoded':inputs.encoded.pop(s)} if s in inputs.encoded else {}))
                        except Exception as exc:
                            trace.event(s,'failed',code='result')
                            persistence.append(exc);self.cancel.set();raise
                        finally:_writer.reset(token)
                        trace.event(s,'saved')
                    else:
                        self.repo.store_state(rid,s,{'计算中':'RUNNING','等待内存':'WAITING_MEMORY',
                                                  '已停止':'PENDING'}.get(state,'FAILED'),error or state,self.epoch)
                    self.progress(s+' · '+state)
                profile=frozen['profile']
                if priority_list.is_catalog_profile(profile):
                    profile=priority_list.catalog_profile(catalogs)
                batch_service.run(None,jobs,profile,workers,notify,self.cancel,input_for=inputs,retain_results=False,
                                  system=getattr(self.backend,'commit_sample',None))
                trace.event(None,'end',ns=trace.last)
                if resources:resources.release_heavy(self)
                if persistence:raise persistence[0]
            checkpoint(self.cancel)
            run=self.repo.get(rid);all_ready=all(s['state']=='READY' for s in run['stores'])
            done=sum(s['state']=='READY' for s in run['stores'])
            message=f'{done}/{len(run["stores"])} 家已计算并保存，等待核对'
            if waiting or getattr(self.backend,'catalog_waits',{}):
                reasons=dict.fromkeys([*waiting.values(),*getattr(self.backend,'catalog_waits',{}).values()])
                self.defer(message+'。'+'；'.join(reasons))
                return
            if following:message+='。未派发门店已登记实际业务日续作 '+following['id']
            if not all_ready:message+='。请查看待处理门店的原因'
            fields={'publication':{'state':'USING_DEFAULT'}} if run['schedule'].get('catalog_source')=='default' else {}
            self.update('等待人工核对',message,state='COMPLETE' if all_ready else 'REVIEW',retry_codes=None,retry_id=None,recovering_process=False,**fields)
        except Cancelled:
            run=self.repo.get(rid)
            action=run.get('control')
            if action=='shutdown':
                self.update('已保存续作进度','下次打开工作台后自动沿原任务续作',state='QUEUED',control=None,recovering_process=True)
            else:self.update('已安全停止','成功结果已保存；继续时沿用原任务和冻结依据',state='ENDED' if action=='end' else 'PAUSED')
        except Exception as exc:
            from scheduled_wait import code as wait_code, temporary
            import logging
            if temporary(exc) and not self.repo.get(rid).get('control'):
                self.defer(str(exc),code=wait_code(exc))
            else:
                logging.exception('定时补货运行未完成 %s',rid)
                self.update('需要处理',str(exc),state='REVIEW')
        finally:
            if resources:resources.release_heavy(self)
            self.backend.release(self.progress)


def workbench_record(repo,rid):
    """Use the existing restore/save/sign path. Opening is explicit and never saves a draft."""
    from version_info import VERSION
    run=repo.get(rid);basis=repo.value(rid,'basis')
    from operating_data.schedules import check
    check(repo,run)
    if not basis:raise ValueError('尚无通过检查的数据，请先处理失败原因')
    catalogs=adopted_catalogs(repo,rid,basis['warehouses'])
    digests=repo.digests(rid)
    loaded=snapshots.input_view(repo,run,catalogs,digests)
    if 'loaded' in digests:
        # Older partial runs retain their original input for already ready stores.
        legacy=repo.value(rid,'loaded')
        loaded=snapshots.merge_legacy_inputs(legacy,loaded)
    if not basis or not loaded:raise ValueError('尚无通过检查的数据，请先处理失败原因')
    entries={s['code']:s for s in run['stores'] if s['state']=='READY'}
    results=snapshots.Results({s:snapshots.Reference(repo.path,rid,'result:'+s,digests['result:'+s]) for s in entries},
                              {s:item['review'] for s,item in entries.items() if 'review' in item})
    if not results:raise ValueError('尚无计算完成的门店')
    if basis.get('new_product_source_rule'):
        bindings=repo.value(rid,'new-product-store-lists',{})
        if entries.keys()-bindings.keys():raise wr.Conflict('原定时任务缺少已完成门店的新品清单版本')
        basis={**basis,'jobs':source_bound_jobs(repo,rid,basis['jobs'],bindings)}
    records=basis['records'];codes=[s['code'] for s in run['stores'] if s['code'] in loaded['stores']]
    loaded['stores']={s:loaded['stores'][s] for s in codes}
    profile=basis['profile']
    if priority_list.is_catalog_profile(profile):
        profile=priority_list.catalog_profile(catalogs)
    payload={'deletion_generations':basis.get('deletion_generations',{}),'warehouse_deletion_generations':basis.get('warehouse_deletion_generations',{}),'schema':1,'day':run['day'],'app_version':VERSION,'model_version':basis['model_version'],
        'active_plan':basis['plan'],'admission_required':True,'loaded':loaded,'catalogs':catalogs,
        'profile':profile,'new_focus':basis.get('new_focus'),'new_product_modes':basis.get('new_product_modes',{}),'results':results,
        'states':{s:{'name':loaded['stores'][s],'state':'已完成' if s in results else '计算失败','error':'' if s in results else '定时任务尚未完成；请在运行记录重试'} for s in codes},
        'input_dirty':False,'store_presets':{s:records[s]['preset'] for s in codes},'store_ui':{s:records[s]['ui'] for s in codes},
        'overrides':{},'default_by_store':{},'sales':[x['path'] for x in loaded['intake']['files']],
        'products':'','legacy':False,'concurrency':basis['workers'],'exception':True,'export_log':[],
        'scheduled_run':rid}
    if run['schedule'].get('automatic_lanes') is True and basis['workers']==4:
        payload['automatic_lanes']=True
    return {'day':run['day'],'saved':run['updated'],'payload':payload},basis


def publish_catalogs(repo,rid,folder):
    """Publish only verified task masters, with all warehouse version checks first.

    Called by the GUI coordinator only while the workbench is idle. The task snapshot
    remains authoritative for its calculation even if a default publication is refused.
    Per-warehouse receipts permit safe local retry after a partial filesystem failure.
    """
    from warehouse_catalog import Repository,WAREHOUSES,stock_publication_warning
    from catalog_write_lock import acquire
    from contextlib import ExitStack
    run=repo.get(rid)
    if run['state'] not in ('COMPLETE','REVIEW','PAUSED'):raise ValueError('请等待本次计算安全结束后采用资料')
    if run['schedule'].get('catalog_source')=='default':
        return '本任务已固定当时的默认仓资料，供本次计算使用',{}
    if run['day']!=sr.stamp().date().isoformat():
        message='原业务日的已采用仓资料继续留存，当前仓资料等待当日采集'
        repo.change(rid,publication={'state':'HISTORICAL_ONLY'},message=message)
        return message,{}
    basis=repo.value(rid,'basis');catalogs=repo.value(rid,'catalogs',{})
    if not basis or not catalogs:raise ValueError('没有可采用的资料')
    master=Repository(folder);publication=run.get('publication',{})
    done=dict(publication.get('digests',{}));intents=dict(publication.get('intents',{}))
    desired={wh:master.publication_digest(data) for wh,data in catalogs.items()}
    issues={wh:warning for wh,data in catalogs.items() if wh not in done
            and (warning:=stock_publication_warning(data))}
    with ExitStack() as locks:
        for wh in WAREHOUSES:
            if wh in catalogs:locks.enter_context(acquire(folder,wh,None))
        for wh in catalogs:
            current=master.current_digest(wh)
            if wh not in done and intents.get(wh)==desired[wh] and current==desired[wh]:
                done[wh]=current
            if current!=done.get(wh,basis['catalog_digests'][wh]):
                error=wh+'当前仓资料已变化，请从资料维护核对，本次原资料已保留'
                repo.change(rid,publication={'state':'NEEDS_REVIEW','digests':done,'intents':intents,'errors':{wh:error}},message=error)
                raise wr.Conflict(error)
        for wh,data in catalogs.items():
            if wh not in done and wh not in issues:
                intents[wh]=desired[wh]
                repo.change(rid,publication={'state':'PUBLISHING','digests':done,'intents':intents})
                if master.current_digest(wh)!=desired[wh]:
                    master.save_locked(data,expected_digest=basis['catalog_digests'][wh])
                done[wh]=desired[wh]
    if issues:
        message=('、'.join(done)+'已更新。' if done else '')+'仓资料发布待核：'+ '；'.join(wh+' '+error for wh,error in issues.items())
        repo.change(rid,publication={'state':'NEEDS_REVIEW','digests':done,'errors':issues},message=message)
        return message,master.snapshots(done)[0]
    repo.change(rid,publication={'state':'PUBLISHED','digests':done},message='当前仓资料已更新，计算结果等待人工核对')
    return '、'.join(catalogs)+'已更新当前资料',master.snapshots(catalogs)[0]
