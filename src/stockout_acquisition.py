"""Analysis-owned intentions over shared native command journals."""
from pathlib import Path
import time
import uuid
from stockout_common import now, today, file_hash, resource_check
from stockout_facts import adopt_catalog, stage_catalog, load_store
from runtime_support import Cancelled, checkpoint


# Hard stop for one worker lease. Individual exports and idle time have
# independent limits; clock ticks and repeat platform polls are not progress.
EXPORT_WAIT_SECONDS = 3*3600
EXPORT_IDLE_SECONDS = 15*60
EXPORT_ITEM_SECONDS = 5*60
_PHASES = {'QUERY_STORE':'查询门店','QUERY_VERIFIED':'准备导出','MENU_READY':'核对范围',
           'INTENT_RECORDED':'等待受理','RETRY_UNSENT_EXPORT':'等待受理',
           'READ_ORIGINAL':'核对原任务','ACCEPTED':'已受理','WAIT_TASK':'等待取件',
           'SAVED':'已取件','RECOVERING':'恢复原任务'}


class ExportTimeout(TimeoutError):
    """A retained command exhausted its wait, not a request to stop the schedule."""


def export_snapshot(items,count):
    accepted=taken=unstarted=review=0
    reached=set()
    stage=''
    working=None
    for pos,item in enumerate(items):
        key=item.get('index',pos)
        state=item['state']
        phase=item.get('phase')
        task=bool(item.get('task_id'))
        if task:
            accepted+=1
            reached.add((key,'accepted'))
        if state=='SUCCEEDED':
            taken+=1
            reached.add((key,'file'))
        elif state in ('FAILED','NEEDS_REVIEW','INTERRUPTED','ENDED'):
            review+=1
            reached.add((key,'review'))
        elif state=='PENDING' and not task and not phase:
            unstarted+=1
        elif state=='RUNNING':
            if phase in ('QUERY_VERIFIED','MENU_READY','INTENT_RECORDED'):
                reached.add((key,phase))
            if phase!='WAIT_TASK':
                stage=_PHASES.get(phase,'核对进度')
                if not task and phase in ('RUNNING','RECOVERING','QUERY_STORE','QUERY_VERIFIED','MENU_READY','INTENT_RECORDED'):
                    working=key
    summary=(f'平台已受理 {accepted} 家 · 已取件 {taken}/{count} 家 · 未提交 {unstarted} 家 · 待核 {review} 家')
    return summary,reached,working,stage or ('等待平台取件' if accepted>taken else '等待原任务')


def _wait_for_export(jobs, client, cid, count, cancel, progress):
    from aoxiang_acquisition import ACTIVE
    started=last=began=time.monotonic()
    stopping=working=shown=None
    reason=''
    seen=set()
    while True:
        job=refresh_job(jobs,client,cid)
        items=(job.get('record') or {}).get('items',[])
        summary,reached,current,stage=export_snapshot(items,count)
        tick=time.monotonic()
        if reached-seen:
            last=tick
            seen.update(reached)
        if current!=working:
            working,began=current,tick
        active=job['state'] in ACTIVE
        if not active or (stopping is not None and tick>=stopping):
            if cancel.is_set():
                raise Cancelled('已请求安全暂停；'+summary+'。继续时先核原任务，不重发已受理项')
            if stopping is not None and job['state'] not in ('SUCCEEDED','COMPLETED_WITH_ERRORS'):
                raise ExportTimeout(f'翱象导出{reason}，{summary}。保留原任务，继续时先核对原结果。')
            progress(summary+(' · 核验已取原件，待核项请继续原任务' if len(items)!=count or any(i['state']!='SUCCEEDED' for i in items) else ' · 核验原件'))
            return job,items
        if stopping is None:
            if cancel.is_set():reason='请求暂停'
            elif tick-started>=EXPORT_WAIT_SECONDS:reason='达到整批安全时限'
            elif tick-last>=EXPORT_IDLE_SECONDS:reason='连续 15 分钟无新回执或阶段进展'
            elif current is not None and tick-began>=EXPORT_ITEM_SECONDS:reason='单店导出前段超过 5 分钟'
            if reason:
                stopping=tick+90
                if job['state']!='PAUSE_REQUESTED':
                    client.request('pause',command_id=cid)
        label='正在暂停，保留原任务' if stopping is not None else stage
        key=(summary,label,int((tick-started)//15))
        if shown!=key:
            progress(f'{label} · {summary} · 已用 {int(tick-started)} 秒，距上次进展 {int(tick-last)} 秒 · 自动核对原任务')
            shown=key
        time.sleep(.4)



class Client:
    def __init__(self, rpc, service):
        self.rpc,self.service=rpc,service
    def request(self, action, **values):
        return self.rpc(self.service, action=action, values=values)


def refresh_job(jobs,client,cid):
    current=jobs.get(cid)
    record=client.request('status',command_id=cid)
    if current.get('record')==record:
        return current
    jobs.observe(cid,record)
    return jobs.get(cid)


def prepare_catalog(repo, source, wh, **values):
    staged = stage_catalog(repo, source, wh, **values)
    return lambda: adopt_catalog(repo, staged)


def verified_catalog(item,*,catalog=None):
    from catalog_sync_validation import candidate
    receipt = item['receipt']
    data = catalog if catalog is not None else candidate(receipt)
    raw_rows = data.get('source_rows', len(data['items']))
    quarantine = {row['商品编码']: {'_row': row['_row'], 'reason': row['reason']}
                  for row in data.get('quarantined', ())}
    native_count = (item.get('native') or {}).get('scope', {}).get('expectedRows')
    if native_count is not None and native_count != raw_rows:
        raise ValueError('平台原始行数与仓原件校验回执不一致')
    if raw_rows != receipt['rows'] + len(quarantine):
        raise ValueError('仓原始、有效及待核条数无法对账')
    return raw_rows, quarantine


def collect_catalogs(repo,rid,rpc,cancel,progress,*,warehouses=None,loader=prepare_catalog,recover_only=False):
    run=repo.run(rid);basis=repo.settings(run['basis'])
    warehouses=warehouses if warehouses is not None else sorted({w for route in basis['routes'].values() for w in (route['primary'],route.get('secondary')) if w})
    if not warehouses:return {}
    external=dict(run['external'])
    admitted={'independent_observation':True} if 'publication_basis' in run or 'publication_basis' in external else {}
    if external.get('catalog_operation'):
        operations=[(external['catalog_operation'],external['catalog_items'])]
    else:
        operations=[]
        external['catalog_owner']=rid
        identifiers=external.setdefault('catalog_operations',{})
        for wh in warehouses:
            if wh not in identifiers:
                if recover_only:continue
                identifiers[wh]=uuid.uuid4().hex
            operations.append((identifiers[wh],[{'warehouse':wh,'expected_catalog_digest':None}]))
        repo.change(rid,external=external)
    from scheduled_wait import code as wait_code
    problems={}
    for operation,items in operations:
        selected=[item['warehouse'] for item in items if item['warehouse'] in warehouses]
        try:
            problems.update(_collect_catalog_batch(repo,rid,rpc,cancel,progress,operation,items,selected,admitted,loader,recover_only))
        except Cancelled:
            raise
        except Exception as error:
            for wh in selected:
                problems[wh]={'code':wait_code(error) or 'CATALOG_UNAVAILABLE','message':str(error)}
                progress(wh+' · '+str(error))
        finally:
            rpc('release_jst')
    latest=repo.run(rid);catalogs=latest['catalogs'];external=latest['external']
    for wh in warehouses:
        if wh not in catalogs and wh not in problems:
            problems[wh]={'code':'SOURCE_PENDING','message':'原仓资料尚未取得，该仓库存待核'}
    external.update(catalogs_pending=bool(problems),catalog_errors=problems)
    repo.change(rid,external=external)
    return catalogs


def _collect_catalog_batch(repo,rid,rpc,cancel,progress,operation,items,warehouses,admitted,loader,recover_only):
    run=repo.run(rid);external=run['external'];client=Client(rpc,'jst')
    checkpoint(cancel)
    result=client.request('sync.start',operation_id=operation,purpose='stockout_analysis',items=items,**admitted,**({'recover_only':True} if recover_only else {}))
    bid=result['batch_id'];state=client.request('sync.status',batch_id=bid)
    if result.get('reused') and not state['running']:
        missing=[i['id'] for i in state['batches'][0]['items'] if not i.get('receipt') and not i.get('adoption')
                 and (not recover_only or (i.get('native') or {}).get('nativeTaskRef'))
                 and (i.get('native') or {}).get('stage') not in ('SUBMITTING','SUBMISSION_UNKNOWN')]
        if missing:client.request('sync.resume',batch_id=bid,item_ids=missing,**({'recover_only':True} if recover_only else {}))
    stop=False;deadline=time.monotonic()+1800
    while True:
        state=client.request('sync.status',batch_id=bid);batch=state['batches'][0]
        if (cancel.is_set() or time.monotonic()>deadline) and not stop:
            client.request('sync.stop',batch_id=bid);stop=True
        for item in batch['items']:
            if item['stage']=='WAIT_HOST' and not item.get('observation') and not stop:
                progress('准备'+item['account']['warehouse']+'分析资料查询依据')
                observation=rpc('observation',warehouse=item['account']['warehouse'])
                client.request('sync.provide_observation',batch_id=bid,item_id=item['id'],token=item['observationRequest'],observation=observation)
        if not state['running']:break
        time.sleep(.4)
    checkpoint(cancel)
    if stop:
        from scheduled_wait import Wait
        raise Wait('TASK_PENDING','仓资料采集仍未完成，稍后继续查原任务')
    # Node confirmed the current actions have exited. Keep the batch receipt
    # and release the actual browser before reading Excel or waiting to write.
    rpc('release_jst')
    catalogs=dict(run['catalogs'])
    root=Path(rpc('jst_root')).resolve()
    errors={}
    observations=dict(external.get('catalog_validation', {}))
    sources=dict(external.get('catalog_sources', {}))
    from catalog_binding_guard import adoption_guard
    from stockout_common import digest
    for item in batch['items']:
        checkpoint(cancel)
        wh=item['account']['warehouse']
        if wh not in warehouses:
            continue
        try:
            if item.get('retirement'):
                raise ValueError('原仓采集已在纠正绑定时本地结束，请明确新建分析采集')
            receipt=item.get('receipt')
            if not receipt:
                status=(item.get('error') or {})
                errors[wh]={'code':status.get('code','SOURCE_PENDING'),
                            'message':status.get('message','原仓资料尚未取得，该仓库存待核')}
                continue
            account=item['account'];native=item.get('native') or {}
            if (native.get('scope',{}).get('coid'),native.get('scope',{}).get('uid'))!=(account['expectedCoid'],account['expectedUid']):
                raise ValueError('仓原件账号与仓绑定不一致，请在连接配置核对账号')
            if receipt['warehouse']!=wh or native.get('sha256')!=receipt['source_sha256']:
                raise ValueError('仓原件与原采集回执不一致，未采用')
            expected_root=root/'downloads'/bid/item['id']
            if any(not Path(receipt[key]).resolve().is_relative_to(expected_root) for key in ('source','candidate')):
                raise ValueError('仓资料不在原任务目录，未采用')
            from operating_data.warehouses import candidate as read_catalog
            projection=read_catalog(repo.root,batch,item,progress,cancel)
            raw_rows,quarantine=verified_catalog(item,catalog=projection)
            use=projection.get('operating')
            source_options={'operating':use,'source_run':rid} if use else {}
            observations[wh]={'raw_rows':raw_rows,'rows':receipt['rows'],'quarantined':quarantine,
                              'source_sha256':receipt['source_sha256']}
            if catalogs.get(wh) not in (None,receipt['source_sha256']):
                raise ValueError('原运行已经采用其他仓资料版本，请核对原凭据')
            observed=(native.get('scope') or {}).get('exportedAt') or (item.get('observation') or {}).get('observed_at')
            if not observed:
                observed=run['day']+'T'+now().split('T',1)[1]
            source={'source_sha256':receipt['source_sha256'],'batch':bid,'item':item['id'],
                    'account':digest([account['expectedCoid'],account['expectedUid']]),'observed':observed}
            previous=sources.get(wh) or {}
            if any(previous[k]!=source[k] for k in ('source_sha256','batch','item','account') if k in previous):
                raise ValueError('已留存的原仓来源与本次批次、任务项或账号不符，保留原记录')
            prepared=None
            if wh not in catalogs:
                prepared=loader(repo,receipt['source'],wh,expected=receipt['source_sha256'],
                                expected_rows=raw_rows,observed=observed,cancel=cancel,
                                progress=progress,quarantine=quarantine,**source_options)
            if prepared:
                with adoption_guard(root,batch,item,cancel,state_reader=lambda bid:client.request('sync.status',batch_id=bid)):
                    sha=prepared()
                catalogs[wh]=sha
            else:
                sha=catalogs[wh]
            if sha!=source['source_sha256']:raise ValueError('仓分析记录与原件摘要不一致')
            sources[wh]=source
            verified=repo.run(rid)['external']
            verified.update(catalog_sources=sources,catalog_validation=observations)
            repo.change(rid,catalogs=catalogs,external=verified)
            if 'current_catalog_digest' in (item.get('observation') or {}) and not item.get('adoption') and run['day']==today():
                publication=rpc('publish_current_catalog',batch_id=bid,item_id=item['id'])
                if publication.get('superseded'):progress(wh+'本次观测已留存，当前仓资料已有更新版本')
                elif publication.get('skipped_reason'):progress(wh+'本次观测已留存，仓资料字段待补。'+publication['skipped_reason'])
                else:progress(wh+'当前仓资料已更新')
            ack={'warehouse':wh,'source_sha256':sha,'purpose':'stockout_analysis','run_id':external['catalog_owner']}
            if not item.get('adoption'):
                client.request('sync.acknowledge_adoption',batch_id=bid,item_id=item['id'],receipt=ack)
            elif item['adoption']!=ack:
                raise ValueError('分析原件曾被其他用途采用，请核对原任务')
        except Cancelled:
            raise
        except Exception as exc:
            from sqlite_write import is_busy
            errors[wh]={'code':getattr(exc,'code',None) or ('WAIT_WRITE_LOCK' if is_busy(exc) else 'CATALOG_VALIDATION'),
                        'message':str(exc)}
            progress(wh+' · '+str(exc))
    return errors


def collect_stores(repo,rid,configuration,rpc,cancel,progress,*,recover_only=False):
    """Use one persisted command with interleaved submission and collection.

    Keep the existing store->command map so pre-0.47.1 single-store intentions
    resume unchanged. A new command owns all still-unassigned, eligible stores.
    Browser actions and local projection remain serial; platform generation overlaps.
    """
    from aoxiang_jobs import Jobs
    from aoxiang_acquisition import prepare,manifest
    from aoxiang_client import ComponentError
    from scheduled_wait import Wait
    jobs=Jobs(repo.root/'aoxiang'/'jobs.sqlite3');client=Client(rpc,'ax')
    root=Path(rpc('ax_root'));run=repo.run(rid);basis=repo.settings(run['basis'])
    recover_only=recover_only or run['day']!=today()
    stores={s['code']:s for s in basis['stores']}
    states={s['store']:s['state'] for s in run['stores']}
    external=run['external'];commands=dict(external.get('ax_commands',{}))
    if commands:jobs.classify_consumers(client,list(dict.fromkeys(commands.values())))
    if set(commands)-set(stores):raise ValueError('原命令关联包含本分析范围外门店，未启动导出')

    def failed(codes,message):
        for code in codes:
            repo.store_result(rid,code,error=message)
            progress(stores[code]['name']+'未完成：'+message)

    # Preserve per-store conflict isolation: one unrelated unfinished business
    # command must not prevent the other selected stores from forming a batch.
    independent='publication_basis' in external
    blocked={}
    for pending in (() if independent else jobs.unfinished()):
        command=pending['command']
        if (command['operation']=='replenishment.export' and command['account_binding']==configuration['account_binding']
                and pending.get('purpose')=='stockout_analysis'):
            for code in command['scope']['warehouse_codes']:blocked[code]=pending['id']
    fresh=[]
    new_command=None
    for code in stores:
        if states[code]=='READY' or code in commands:continue
        if code in blocked:
            failed([code],'该门店已有未完成或待核对的原采集，请先处理原任务：'+blocked[code])
        else:fresh.append(code)
    if fresh and recover_only:
        failed(fresh,'未提交项已跨日，仅核对原任务，不新建导出')
    if fresh and not recover_only:
        checkpoint(cancel)
        try:
            job=prepare(jobs,configuration,fresh,'refresh',day=run['day'],purpose='stockout_analysis',owner=rid,independent=independent)
            new_command=job['id']
            commands.update({code:job['id'] for code in fresh})
            external['ax_commands']=commands
            # Bind every store before the first external reserve. Replays retain
            # this exact immutable command, including after a lost response.
            repo.change(rid,external=external)
        except Exception as exc:
            failed(fresh,str(exc))
            # Do not dispatch an intention whose analysis association failed.
            raise
    groups={}
    for code in stores:
        if code in commands:groups.setdefault(commands[code],[]).append(code)
    for cid,codes in groups.items():
        wanted=[code for code in codes if states[code]!='READY']
        if not wanted:continue
        checkpoint(cancel);resource_check(repo.folder)
        try:
            job=jobs.get(cid);command=job['command']
            if (job['context'].get('purpose')!='stockout_analysis' or command['operation']!='replenishment.export'
                    or [c for c in command['scope']['warehouse_codes'] if c in codes]!=codes
                    or command['account_binding']!=configuration['account_binding']
                    or command['basis_versions']['store_mapping']!=configuration['store_mapping_version']):
                raise ValueError('原命令用途、门店范围或连接身份不符，未重试')
            progress(f'批量采集 {len(codes)} 家：'+('每批最多 4 店，交替提交和取件' if cid==new_command else '先核对原任务，复用已取得的文件'))
            if cid==new_command:
                if today()!=run['day']:raise ValueError('已跨日，未提交新导出')
                jobs.dispatch(client,cid)
            else:
                # A persisted PREPARED intent may have lost its acceptance reply.
                # Query it before dispatch, and never replace the original id.
                try:
                    job=refresh_job(jobs,client,cid)
                except (ComponentError,Wait) as exc:
                    # The worker bridge transports component errors as Wait.
                    if (recover_only or today()!=run['day'] or exc.code!='COMMAND_NOT_FOUND' or job['state']!='PREPARED'
                            or job.get('record') is not None or job['context'].get('local_ended_codes')):
                        raise
                    checkpoint(cancel)
                    jobs.dispatch(client,cid)
                else:
                    checkpoint(cancel)
                    if job['state'] in ('PAUSED','INTERRUPTED'):
                        jobs.observe(cid,client.request('resume',command_id=cid))
                    elif job['state']=='NEEDS_REVIEW':
                        try:
                            jobs.observe(cid,client.request('collection.continue',command_id=cid))
                        except (ComponentError,Wait) as exc:
                            # No independently runnable item. Still read completed files below.
                            if exc.code!='COMMAND_TRANSITION':raise
                    elif job['state']=='COMPLETED_WITH_ERRORS' and not recover_only:
                        indices=[i['index'] for i in job['record']['items'] if i['state']=='FAILED' and i['warehouse_code'] in wanted]
                        if indices:jobs.observe(cid,client.request('retry',command_id=cid,indices=indices,sequence=job['sequence']))
            job,items=_wait_for_export(jobs,client,cid,len(command['scope']['warehouse_codes']),cancel,progress)
            if not any(i['state']=='SUCCEEDED' for i in items):
                reasons=[(i.get('error') or {}).get('message','') for i in items]
                raise ValueError('原导出尚未取得可用原件：'+('；'.join(x for x in reasons if x) or job['state'])+'。保留原任务编号，继续时先核对原结果。')
            value=manifest(job,root,use='stockout',progress=progress,cancel=cancel)
            files={item['warehouse_code']:item for item in value['files']}
            omitted={item['warehouse_code']:item for item in value['omitted']}
            for code in wanted:
                checkpoint(cancel);resource_check(repo.folder)
                try:
                    if code not in files:
                        item=omitted[code];reason=(item.get('error') or {}).get('message') or item['state']
                        raise ValueError('原导出尚未取得可用原件：'+reason+'。保留原任务编号，继续时先核对原结果。')
                    file=files[code];progress('校验并解析 '+stores[code]['name']+'；其余原件保留在磁盘')
                    from stockout_common import date_of
                    if date_of(file['collected_at'])!=run['day']:
                        raise ValueError('原件查询日期与缺货业务日不同，保留原件，不纳入原日')
                    choice=file.get('operating')
                    load_store(repo,rid,code,file['file'],observed=file['collected_at'],expected=file['sha256'],
                               expected_rows=file['rows'],cancel=cancel,progress=progress,
                               **({'operating':choice} if choice and choice['mode']=='active' else {}))
                except Cancelled:raise
                except Exception as exc:failed([code],str(exc))
        except (Cancelled,ExportTimeout):raise
        except Exception as exc:
            checkpoint(cancel)
            failed(wanted,str(exc))


def recorded_progress(repo,rid):
    # Read only our local receipts. Old runs may contain a command per store or
    # refer to a subset of an older command after selective re-export.
    from aoxiang_jobs import Jobs
    run=repo.run(rid)
    refs=run['external'].get('ax_commands',{})
    if not refs:return ''
    path=repo.root/'aoxiang'/'jobs.sqlite3'
    if not path.is_file():return '原作业库未找到，请核对原记录'
    jobs=Jobs(path)
    selected={}
    for cid in dict.fromkeys(refs.values()):
        record=(jobs.get(cid) or {}).get('record') or {}
        for item in record.get('items',[]):
            code=item['warehouse_code']
            if refs.get(code)==cid:selected[code]=item
    if not selected:return '原任务尚无可核对回执，请继续核对原任务'
    summary=export_snapshot(selected.values(),len(run['stores']))[0]
    missing=len(run['stores'])-len(selected)
    return summary+(f' · 另有 {missing} 家回执待核' if missing else '')


def execute(repo,rid,rpc,cancel,progress=lambda _:None,*,catalogs_prepared=False,recover_only=False):
    run=repo.run(rid)
    if run['state'] in {'COMPLETE','PARTIAL','ENDED'}:
        raise ValueError('已发布任务请创建新修订，不可覆盖')
    if (run['external'].get('hub_owner') or run['trigger'].startswith('hub:')) and not catalogs_prepared:
        raise ValueError('这是统一缺货率作业，请在上方组合记录继续；不会另发仓导出')
    repo.change(rid,state='RUNNING',message='核对分析已采用设置及平台身份')
    try:
        basis=repo.settings(run['basis']);checkpoint(cancel);resource_check(repo.folder)
        from aoxiang_current_login import current_configuration
        client=Client(rpc,'ax');configuration=current_configuration(client,progress,cancel)
        if not configuration.get('configured') or not configuration.get('enabled'):
            raise ValueError('翱象连接尚未启用，请在原连接配置完成核验')
        available={s['buyerWarehouseCode'] for s in configuration['targets']}
        if any(s['code'] not in available for s in basis['stores']):
            raise ValueError('分析所选门店已不在核验绑定中，请核对门店身份后重新采用设置')
        external=dict(run['external']);identity={'account':configuration['account_binding'],'mapping':configuration['store_mapping_version']}
        if external.get('identity') and external['identity']!=identity:
            raise ValueError('连接身份或门店绑定已变更，不能把当前账号数据接入原任务；请核对原任务')
        external['identity']=identity;repo.change(rid,external=external)
        rpc('release_ax')
        # A resumed run keeps successful catalogs. Never silently switch its basis.
        if not catalogs_prepared and not external.get('catalogs_frozen'):
            collect_catalogs(repo,rid,rpc,cancel,progress,recover_only=recover_only or run['day']!=today())
            external=repo.run(rid)['external'];external['catalogs_frozen']=not external.get('catalogs_pending',False);repo.change(rid,external=external)
        collect_stores(repo,rid,configuration,rpc,cancel,progress,recover_only=recover_only)
        checkpoint(cancel)
        return repo.publish(rid)
    except Cancelled as exc:
        repo.change(rid,state='PAUSED',message=str(exc));raise
    except Exception as exc:
        repo.change(rid,state='REVIEW',message=str(exc));raise


def finish_local(repo,rid,rpc,cancel):
    """End local analysis without losing outstanding native commands or enabling duplicates."""
    run=repo.run(rid)
    if run['state'] in {'COMPLETE','ENDED'}:return run
    # No forced detach: shared outstanding commands must be reconciled first.
    from aoxiang_jobs import Jobs
    operations=set(run['external'].get('catalog_operations',{}).values())
    if run['external'].get('catalog_operation'):operations.add(run['external']['catalog_operation'])
    if operations:
        state=Client(rpc,'jst').request('sync.status')
        batches=[b for b in state.get('batches',[]) if b.get('operation_id') in operations]
        if len(batches)!=len(operations) or any(not item.get('adoption') for batch in batches for item in batch['items']):
            raise ValueError('原仓导出尚未完成核对和留存，请继续原分析任务；原任务关联已保留')
    if run['external'].get('ax_commands'):
        jobs=Jobs(repo.root/'aoxiang'/'jobs.sqlite3');client=Client(rpc,'ax')
        for cid in dict.fromkeys(run['external']['ax_commands'].values()):
            checkpoint(cancel);job=refresh_job(jobs,client,cid)
            if job['state'] not in {'ENDED','CANCELLED'}:
                if job['state'] in {'QUEUED','RUNNING','PAUSE_REQUESTED'}:
                    client.request('pause',command_id=cid)
                    deadline=time.monotonic()+90
                    while job['state'] in {'QUEUED','RUNNING','PAUSE_REQUESTED'}:
                        checkpoint(cancel)
                        if time.monotonic()>deadline:raise ValueError('原页面动作仍在安全收尾，未强杀；请稍后结束')
                        time.sleep(.15);job=refresh_job(jobs,client,cid)
                jobs.maintenance_apply(client,jobs.maintenance_preview(client,cid,'end',purpose='stockout_analysis',owner=job['context'].get('owner')))
    with repo.connect(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        current=db.execute('SELECT state,updated FROM runs WHERE id=?',(rid,)).fetchone()
        if tuple(current)!=(run['state'],run['updated']):raise ValueError('任务核对期间发生变化，请重新结束')
        external=dict(run['external']);external['catalogs_pending']=False
        from stockout_common import encoded,now
        db.execute("UPDATE runs SET state='ENDED',message=?,updated=?,external=? WHERE id=?",
                   ('已结束本地分析；成功原件及平台证据保留',now(),encoded(external),rid))
    return repo.run(rid)


def reexport_preview(repo,rid,codes,rpc,cancel,progress):
    from aoxiang_jobs import Jobs
    from stockout_common import digest
    run=repo.run(rid)
    if run['day']!=today():raise ValueError('历史观测不能混入今日库存，请使用“重新采集今日资料”建立今日作业')
    if run['external'].get('recalculate'):raise ValueError('这是离线重算作业；请在原采集作业中选择门店重导，或采集今日资料')
    if not codes or not set(codes).issubset({s['store'] for s in run['stores']}):raise ValueError('请选择本作业要重新导出的门店')
    with repo.connect() as db:
        publication=db.execute('SELECT d.publication,p.run FROM current_days d JOIN publications p ON p.id=d.publication WHERE d.day=?',(today(),)).fetchone()
        if publication and publication['run']!=rid:raise ValueError('今日日报已有后续作业，请选择当前日报对应作业重导，避免替换后来结果')
        dates={r[0] for r in db.execute('SELECT s.day FROM run_stores r JOIN store_snapshots s ON s.id=r.snapshot WHERE r.run=? AND r.store NOT IN ('+','.join('?' for _ in codes)+')',(rid,*codes))}
        if dates-{today()}:raise ValueError('未选门店包含其他日期的观测，不能与今日库存混合；请重新采集今日资料')
    client=Client(rpc,'ax');configuration=client.request('configuration')
    if (run['external'].get('identity') or {}).get('account',configuration['account_binding'])['merchant_code']!=configuration['account_binding']['merchant_code']:
        raise ValueError('原分析商家与当前商家不同，未结束原任务')
    plan=Jobs(repo.root/'aoxiang'/'jobs.sqlite3').reexport_preview(client,configuration,codes,purpose='stockout_analysis',progress=progress,cancel=cancel.is_set)
    plan.update(run=rid,updated=run['updated'],source_digest=digest(run),configuration=configuration,publications={today():publication['publication'] if publication else None})
    return plan


def reexport(repo,plan,rpc,cancel,progress):
    from aoxiang_jobs import Jobs
    from stockout_common import now,digest
    run=repo.run(plan['run'])
    if digest(run)!=plan['source_digest'] or run['day']!=today():raise ValueError('分析作业或日期已变化，请重新核对重导范围')
    with repo.connect() as db:
        for day,expected in plan['publications'].items():
            current=db.execute('SELECT publication FROM current_days WHERE day=?',(day,)).fetchone()
            if (current['publication'] if current else None)!=expected:raise ValueError('今日日报已变化，未重导；请重新核对当前作业')
    checkpoint(cancel)
    Jobs(repo.root/'aoxiang'/'jobs.sqlite3').reexport_apply(Client(rpc,'ax'),plan)
    # Freeze the former analysis revision; original snapshots/publications stay available.
    if run['state'] not in {'COMPLETE','PARTIAL','ENDED'}:
        with repo.connect(write=True) as db:
            db.execute("UPDATE runs SET state='ENDED',updated=?,message=? WHERE id=? AND updated=?",(now(),'所选门店已转入重导修订，原件及其他门店任务保留',run['id'],run['updated']))
    new=repo.new_run(source_run=run['id'],trigger='reexport:'+plan['id'],reexport_scope=plan['codes'],reexport_publications=plan['publications'])
    progress('所选门店重新导出；其他已完成门店沿用原快照，未完成门店接续原任务')
    return execute(repo,new['id'],rpc,cancel,progress)
