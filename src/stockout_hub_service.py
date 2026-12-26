"""Recoverable analysis orchestration. Native capture once; two independent consumers."""
import json
import sqlite3
import uuid
from pathlib import Path
from stockout_common import atomic_json,read_json,now,today,date_of,digest,file_hash,resource_check,WAREHOUSES
from runtime_support import checkpoint,Cancelled

MODES={'store':'只跑门店','warehouse':'只跑大仓','both':'门店与大仓一起跑'}
TERMINAL={'COMPLETE','ENDED'}


class Journal:
    def __init__(self,root):
        self.root=Path(root);self.folder=self.root/'analysis'/'stockout_hub'
    def path(self,rid):
        if not isinstance(rid,str) or len(rid)!=32 or any(c not in '0123456789abcdef' for c in rid):raise ValueError('分析作业编号无效')
        return self.folder/'runs'/(rid+'.json')
    def run(self,rid):return read_json(self.path(rid))
    def change(self,rid,**values):
        row=self.run(rid);row.update(values,updated=now());atomic_json(self.path(rid),row);return row
    def recent(self,*,limit=100,include=None):
        folder=self.folder/'runs'
        if not folder.exists():return []
        keys=('id','trigger','mode','day','state','created','updated','stores','warehouses','required','errors','store_run','warehouse_run','planned_at','planned_day','waits','layer_status','export_status')
        paths=sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)
        window=paths[:limit]
        if include and limit is not None:
            requested=next((p for p in paths[limit:] if p.stem==include),None)
            if requested: window.append(requested)
        return [{k:r[k] for k in keys if k in r} for p in window for r in [read_json(p)]]
    def settings(self,basis):return basis


def preview(root,mode,warehouses=None,*,basis_version=None):
    if mode not in MODES:raise ValueError('请选择运行范围')
    from stockout_repository import Repository as Stores
    from warehouse_stockout import Repository as Warehouses,warehouses as check_warehouses
    stores=Stores(root);wh=Warehouses(root);settings=stores.settings(basis_version) if mode!='warehouse' and stores.path.exists() else None
    if mode!='warehouse' and not settings:raise ValueError('请先在门店缺货选择门店并采用供货设置')
    outputs=check_warehouses(warehouses if warehouses is not None else wh.selected()) if mode!='store' else []
    required=sorted(set(outputs)|{w for r in (settings or {}).get('routes',{}).values() for w in (r.get('primary'),r.get('secondary')) if w in WAREHOUSES})
    day=today();store_pub=None;warehouse_pubs={w:None for w in outputs}
    if mode!='warehouse' and stores.path.is_file():
        with stores.connect() as db:
            current=db.execute('SELECT publication FROM current_days WHERE day=?',(day,)).fetchone()
            if current:store_pub=current[0]
    if outputs and wh.path.is_file():
        with wh.connect() as db:
            for item in db.execute('SELECT warehouse,snapshot FROM current WHERE day=?',(day,)):
                if item[0] in warehouse_pubs:warehouse_pubs[item[0]]=item[1]
    result={'mode':mode,'day':day,'basis':settings,'warehouses':outputs,'required':required,
            'stores':(settings or {}).get('stores',[]),
            'publication_basis':{'store':store_pub,'warehouse':warehouse_pubs}}
    if settings:
        from stockout_settings import supply_limits
        result['supply_limits'] = supply_limits(stores.root, settings['stores'])
    result['token']=digest(result)
    return result


def create(journal,plan,*,trigger='manual',run_id=None,planned_at=None):
    if run_id and journal.path(run_id).exists():
        old=journal.run(run_id)
        if old.get('trigger')!=trigger or old['mode']!=plan['mode'] or old['day']!=plan['day']:
            raise ValueError('原缺货运行与登记的范围不符')
        return old
    recent=journal.recent() if trigger!='manual' or 'publication_basis' not in plan else []
    for old in recent:
        if not run_id and trigger!='manual' and old.get('trigger')==trigger:return journal.run(old['id'])
    if run_id:
        body={key:value for key,value in plan.items() if key!='token'}
        if plan.get('token')!=digest(body) or plan['day']!=today():raise ValueError('原时点冻结的采集依据不完整')
    elif preview(journal.root,plan['mode'],plan['warehouses'])!=plan:
        raise ValueError('选择或分析设置已变化，请重新确认运行范围')
    for old in recent:
        if old['state'] not in TERMINAL and 'publication_basis' not in plan:
            frozen=journal.run(old['id'])
            # A finished warehouse consumer must not be held hostage by an AX
            # failure. Its native warehouse capture is already fully reconciled.
            independent=False
            if plan['mode']=='warehouse' and old['state']=='PARTIAL' and frozen['external'].get('catalogs_frozen'):
                from warehouse_stockout import Repository
                wh=Repository(journal.root)
                independent=not old.get('warehouse_run') or wh.run(old['warehouse_run'])['state']=='COMPLETE'
            if not independent:raise ValueError('请先继续或结束统一分析原作业：'+old['id'])
    rid=run_id or uuid.uuid4().hex
    row={**{k:v for k,v in plan.items() if k!='token'},'id':rid,'trigger':trigger,'state':'PREPARED','created':now(),'updated':now(),
         'external':{},'catalogs':{},'errors':{},'store_run':uuid.uuid4().hex if plan['mode']!='warehouse' else None,
         'warehouse_run':uuid.uuid4().hex if plan['mode']!='store' else None}
    if planned_at:row.update(planned_at=planned_at,planned_day=planned_at[:10])
    atomic_json(journal.path(rid),row)
    if plan['mode']!='store':atomic_json(journal.root/'analysis'/'warehouse_stockout'/'selection.json',plan['warehouses'])
    return row


def actual_day_if_unsubmitted(journal,row):
    """Start the first realtime observation on its actual day."""
    day=today()
    if not row.get('planned_at') or row['day']==day or row['state'] in TERMINAL:
        return row
    external=row['external']
    if row['catalogs'] or external.get('catalog_operation') or external.get('catalog_operations'):
        return row
    if row.get('store_run'):
        from stockout_repository import Repository as Store
        store=Store(journal.root)
        if store.path.exists():
            with store.connect() as db:
                if db.execute('SELECT 1 FROM runs WHERE id=?',(row['store_run'],)).fetchone():
                    return row
    if row.get('warehouse_run'):
        from warehouse_stockout import Repository as Warehouse
        wh=Warehouse(journal.root)
        if wh.path.exists():
            with wh.connect() as db:
                if db.execute('SELECT 1 FROM runs WHERE id=?',(row['warehouse_run'],)).fetchone():
                    return row
    bases=preview(journal.root,row['mode'],row['warehouses'])['publication_basis']
    return journal.change(row['id'],day=day,publication_basis=bases,
                          prior_observation_day=row['day'])


def children(journal,row):
    stores=wh=None
    if row['store_run']:
        from stockout_repository import Repository
        stores=Repository(journal.root);stores.initialize()
        expected=row.get('publication_basis')
        stores.new_run(run_id=row['store_run'],basis_version=row['basis']['version'],trigger='hub:'+row['id'],day=row['day'],source_run=row.get('store_source'),
                       supply_limits=row.get('supply_limits', False),
                       publication_basis={row['day']:expected['store']} if expected and not row.get('store_source') else None)
    if row['warehouse_run']:
        from warehouse_stockout import Repository
        wh=Repository(journal.root);wh.initialize()
        wh.new_run(row['warehouses'],run_id=row['warehouse_run'],source='hub:'+row['id'],day=row['day'])
    return stores,wh


def execute(journal,rid,rpc,cancel,progress=lambda _:None):
    from stockout_acquisition import collect_catalogs,execute as collect_stores,ExportTimeout
    from stockout_acquisition import prepare_catalog
    import warehouse_stockout as warehouse
    row=actual_day_if_unsubmitted(journal,journal.run(rid))
    if row['state'] in TERMINAL:return row
    recover_only=row['day']!=today()
    if recover_only and not (row.get('planned_at') or row['trigger'].startswith('schedule:')):
        raise ValueError('原手动作业已跨日，请按原采集记录核对')
    checkpoint(cancel);resource_check(journal.root);stores,wh=children(journal,row)
    from scheduled_wait import temporary
    errors={};waits={};journal.change(rid,state='RUNNING',errors=errors,waits=waits,export_status='')
    try:
        def load(repo,path,code,**values):
            checkpoint(cancel)
            observed=values['observed']
            if date_of(observed)!=row['day']:
                raise ValueError('原文件观测业务日与缺货任务不同，库存按原观测日期留存')
            if stores and values.get('operating'):
                values['source_run']=row['store_run']
            store_commit=prepare_catalog(stores,path,code,**values) if stores else None
            warehouse_commit=None
            if wh and code in row['warehouses']:
                run=wh.run(row['warehouse_run'])
                if code in run['external'].get('deleted_warehouses',[]):
                    raise ValueError('原大仓分析已删除，旧任务不会恢复它')
                with wh.connect() as db:
                    existing=db.execute('SELECT s.* FROM run_snapshots r JOIN snapshots s ON s.id=r.snapshot WHERE r.run=? AND r.warehouse=?',(run['id'],code)).fetchone()
                if existing and existing['source_sha']!=values['expected']:
                    raise ValueError('原仓快照与回执不同，未换用新库存')
                if not existing:
                    if run['state']=='COMPLETE':
                        raise ValueError('原大仓结果已删除，不能由旧任务恢复')
                    staged=warehouse.stage_master(wh,path,code,run=run['id'],**values)
                    warehouse_commit=lambda:warehouse.adopt_master(wh,staged)
            def commit():
                if store_commit:
                    store_commit()
                if warehouse_commit:
                    warehouse_commit()
                if wh and code in row['warehouses']:
                    expected=row.get('publication_basis')
                    publication={'expected':expected['warehouse'][code]} if expected else {}
                    try:wh.publish(row['warehouse_run'],code,once=True,timeout=.05,**publication)
                    except warehouse.PublicationChanged as exc:errors['warehouse:'+code]=str(exc)
                return values['expected']
            return commit
        from stockout_layering import published_catalogs, relayer_current
        try:
            if not row['external'].get('catalogs_frozen'):
                requested = row['required']
                if stores and row['mode'] == 'store':
                    external = dict(row['external'])
                    outstanding = set(external.get('catalog_operations', {}))
                    if not external.get('catalog_operation'):
                        adopted,sources = published_catalogs(journal,stores,row['day'],
                            set(requested)-row['catalogs'].keys()-outstanding,cancel,progress)
                        if adopted:
                            external.setdefault('layer_sources',{}).update(sources)
                            journal.change(rid,external=external,catalogs={**row['catalogs'],**adopted})
                        requested = [code for code in requested if code not in external.get('layer_sources', {})]
                collect_catalogs(journal,rid,rpc,cancel,progress,warehouses=requested,loader=load,recover_only=recover_only)
                latest=journal.run(rid);external=latest['external'];external['catalogs_frozen']=not external.get('catalogs_pending',False)
                journal.change(rid,external=external)
                for code, problem in external.get('catalog_errors', {}).items():
                    category='catalog:'+code
                    errors[category]=code+' · '+problem['message']
                    if (temporary(problem['code'],problem['message']) or
                            row.get('planned_at') and problem['code']=='SOURCE_PENDING'):
                        waits[category]=errors[category]
        except Cancelled:raise
        except Exception as exc:
            errors['catalog']=str(exc)
            if temporary(exc):waits['catalog']=str(exc)
            progress('仓资料部分未完成：'+str(exc))
        row=journal.run(rid)
        if wh:
            with wh.connect() as db:ready=[r[0] for r in db.execute('SELECT warehouse FROM run_snapshots WHERE run=?',(row['warehouse_run'],))]
            wh.change(row['warehouse_run'],state='COMPLETE' if len(ready)==len(row['warehouses']) else 'PARTIAL',message=f'已留存 {len(ready)}/{len(row["warehouses"])} 仓；统一作业 '+rid)
            if len(ready)!=len(row['warehouses']):errors['warehouse']='部分仓资料未完成，未采仓不补0'
        checkpoint(cancel)
        if wh and not stores and ready:
            try:
                relayer_current(journal,row['day'],cancel,progress)
            except Cancelled:
                raise
            except Exception as exc:
                errors['layer']='同日门店分层补算待续：'+str(exc)
                if temporary(exc):waits['layer']=errors['layer']
        if stores:
            child=stores.run(row['store_run'])
            if child['state']=='PARTIAL':
                layered=relayer_current(journal,row['day'],cancel,progress,expected_owner=rid)
                if layered:
                    row=journal.run(rid);child=layered
                elif journal.run(rid)['store_run']!=child['id']:
                    row=journal.run(rid);child=stores.run(row['store_run'])
            if any(s['state']=='CLEANED' for s in child['stores']):raise ValueError('原门店分析已删除，旧作业不会恢复它')
            retry_stores=any(item['state']!='READY' for item in child['stores'])
            if child['state']=='PARTIAL' and retry_stores:
                with stores.connect() as db:
                    own=db.execute('SELECT max(id) FROM publications WHERE run=? AND day=?',(child['id'],row['day'])).fetchone()[0]
                    current=db.execute('SELECT publication FROM current_days WHERE day=?',(row['day'],)).fetchone()
                if not own or not current or current[0]!=own:raise ValueError('门店日报已更新或删除；旧组合任务不会覆盖它，请核对当前日报')
                new=uuid.uuid4().hex;journal.change(rid,store_source=child['id'],store_run=new)
                row=journal.run(rid)
                stores.new_run(run_id=new,source_run=child['id'],trigger='hub:'+rid,day=row['day'],
                               publication_basis={row['day']:own},retain_ready=True)
                child=stores.run(new)
            if child['state']=='ENDED':raise ValueError('门店子任务已结束，旧统一任务不会重建它')
            if child['state']=='PARTIAL':
                errors['store']='门店原件已留存，等待同日仓资料完成分层'
            elif child['state']!='COMPLETE':
                required={a for r in row['basis'].get('routes',{}).values() for a in (r.get('primary'),r.get('secondary')) if a}
                ext=child['external'];ext.update(hub_owner=rid,catalogs_frozen=True,catalogs_pending=any(w not in row['catalogs'] for w in required))
                stores.change(child['id'],external=ext,catalogs={w:s for w,s in row['catalogs'].items() if w in required})
                try:
                    result=collect_stores(stores,child['id'],rpc,cancel,progress,catalogs_prepared=True,recover_only=recover_only)
                    if result['state']!='COMPLETE':errors['store']='门店已完成部分范围；可继续补未完成项'
                except (Cancelled,ExportTimeout):raise
                except Exception as exc:
                    errors['store']=str(exc)
                    if temporary(exc):waits['store']=str(exc)
                    progress('门店分析未完成：'+str(exc))
        layer_status=None
        if stores:
            from stockout_acquisition import recorded_progress
            try:
                status=recorded_progress(stores,row['store_run'])
            except (OSError,ValueError,KeyError,RuntimeError,sqlite3.Error):
                status='回执摘要暂不可用，请核对原任务'
            journal.change(rid,export_status=status)

            from stockout_layering import coverage
            layer_status=coverage(stores,row['store_run'])
        return journal.change(rid,state='PARTIAL' if errors else 'COMPLETE',errors=errors,waits=waits,layer_status=layer_status)
    except BaseException as exc:
        journal.change(rid,state='PAUSED' if isinstance(exc,Cancelled) else 'REVIEW',errors={**errors,'run':str(exc)})
        raise


def end(journal,rid,rpc,cancel):
    row=journal.run(rid)
    if row['state'] in TERMINAL:return row
    # Keep native task ownership, results and receipts; reconcile rather than detach.
    from stockout_acquisition import Client,finish_local
    if row['external'].get('catalog_operation'):
        state=Client(rpc,'jst').request('sync.status')
        batch=next((b for b in state.get('batches',[]) if b.get('operation_id')==row['external']['catalog_operation']),None)
        if batch and state.get('running') and Client(rpc,'jst').request('sync.status',batch_id=batch['id']).get('running'):
            raise ValueError('已请求仓采集安全停止，请稍后再次结束；原任务保留')
    if row['store_run']:
        from stockout_repository import Repository
        repo=Repository(journal.root)
        if repo.path.exists():
            child=repo.run(row['store_run'])
            if child['state'] not in ('COMPLETE','PARTIAL','ENDED'):finish_local(repo,child['id'],rpc,cancel)
    return journal.change(rid,state='ENDED')
