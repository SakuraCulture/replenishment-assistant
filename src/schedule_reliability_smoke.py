"""Windows acceptance for schedule durability and historical warehouse receipts."""
import os
from pathlib import Path
import sys
import time
import traceback
import uuid
from contextlib import closing
from datetime import timedelta
import sqlite3
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest

from stockout_common import atomic_json, read_json
from version_info import diagnostic


def wait(predicate, seconds=50):
    end=time.monotonic()+seconds
    while not predicate():
        if time.monotonic()>=end:raise TimeoutError('等待原任务超时')
        QTest.qWait(30)


def clock_case(out):
    from datetime import datetime
    from scheduled_replenishment import Repository, TZ
    from work_repository import Repository as Work
    folder=out/'virtual-clock';work=Work(folder)
    now=datetime(2026,11,27,6,29,tzinfo=TZ)
    repo=Repository(work.path,lambda:now)
    repo.save_schedule({'name':'唤醒补登验收','plan_id':'isolated','kind':'weekly','weekdays':list(range(7)),
                        'time':'06:30','enabled':True,'reuse_verified_bindings':True})
    now=datetime(2026,11,29,7,0,tzinfo=TZ)
    assert repo.register_due()==3
    slots=repo.triggers.pending()
    assert [row[1][:10] for row in slots]==['2026-11-27','2026-11-28','2026-11-29']
    assert repo.register_due()==0
    now-=timedelta(hours=1)
    assert repo.register_due()==0
    claimed=repo.handoff_due();first=repo.claim(claimed[0]['id'])
    assert first['planned_day']=='2026-11-27' and first['day']=='2026-11-29'
    assert first['id']==slots[0][2]
    return {'clock':'injected Beijing clock','original_slots':[row[1] for row in slots],
            'run_ids':[row[2] for row in slots],'actual_day':first['day'],'duplicate_on_rewind':0}


def writer_case(win, out, report):
    from scheduled_replenishment import Repository, SchedulerLock, signature, stamp
    from scheduled_smoke import SyntheticPlatforms, fixture
    report['clock_replay']=clock_case(out)
    manager=win.scheduled
    codes=tuple(f'Q{i:02}' for i in range(1,29))
    plan,catalogs,manifest=fixture(out/'settings',codes,'分仓写锁续作验收')
    manager.platform=lambda cancel:SyntheticPlatforms(manager.repo,catalogs,manifest,cancel,{'calls':[]})
    win.job_dirty=True
    now=stamp()
    due=now.replace(second=0,microsecond=0)-timedelta(minutes=1)
    manager.repo.ensure()
    plans=manager.dispatch.plans
    plans.clock=lambda:due-timedelta(minutes=1)
    task=dict(id='restock',kind='restock',enabled=True,retry=False,name=plan['name'],
              presets={str(due.weekday()):plan},
              template={'workers':1,'reuse_verified_bindings':True})
    plans.save(dict(name='写锁续作验收',kind='once',date=due.date().isoformat(),
                    time=due.strftime('%H:%M'),enabled=True,tasks=[task],start='restock'))
    competitor=SchedulerLock(manager.folder)
    assert manager.owner and not competitor.acquire()
    with closing(sqlite3.connect(manager.repo.path,timeout=1)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        blocked_since=time.monotonic()
        plans.clock=stamp
        wait(lambda:bool(plans.pending_restock()))
        (rid, planned),=plans.pending_restock()
        assert planned==due.isoformat() and not manager.repo.list()['items']
        ui=win.timed_workbench.open();ui.tabs.setCurrentIndex(2);ui.refresh_collections()
        assert any(r[4]==rid and r[0]=='补货登记' for r in ui.collect_rows)
        ui.grab().save(str(out/'01-持锁原时点排队.png'));ui.close()
        atomic_json(out/'queue-during-lock.json',{'run_id':rid,'planned_at':planned,'observed':stamp().isoformat()})
        wait(lambda:time.monotonic()-blocked_since>=125,seconds=135)
        held=round(time.monotonic()-blocked_since,3)
        assert plans.pending_restock()==[(rid,planned)] and not manager.repo.list()['items']
        lock.rollback()
    def ready():
        rows=manager.repo.list()['items']
        return bool(rows) and rows[0]['state']=='COMPLETE' and not manager.worker
    wait(ready)
    result,=manager.repo.list()['items']
    assert result['id']==rid and len(result['stores'])==28 and not plans.pending_restock()
    records=[]
    for store in codes:
        value=manager.repo.value(result['id'],'result:'+store)
        assert value['rows'] and result['day']==stamp().date().isoformat()
        records.append({'store':store,'sha256':signature(value),
                        'sku_count':len(value['rows']),'amount':value['summary']['amount']})
    manager.open_history();dialog=manager.dialog;dialog.tabs.setCurrentIndex(1)
    wait(lambda:not dialog.worker)
    dialog.grab().save(str(out/'02-原号自动完成.png'));dialog.close()
    from warehouse_catalog import Repository as Catalogs, revision
    masters=Catalogs(manager.folder)
    sd=masters.catalogs()['山东仓']
    sd['items']['0001']['可用数']=999
    sd['revision']=revision(sd['items']);masters.save(sd)
    changed=masters.current_digest('山东仓')
    win.job_dirty=False;manager.poll()
    wait(lambda:manager.repo.get(rid).get('publication',{}).get('state')=='NEEDS_REVIEW')
    final=manager.repo.get(rid)
    assert final['state']=='COMPLETE' and masters.current_digest('山东仓')==changed
    assert all(signature(manager.repo.value(rid,'result:'+item['store']))==item['sha256'] for item in records)
    report.update(lock_held_seconds=held,original_run_id=rid,planned_at=planned,started_at=result['started_at'],
                  day=result['day'],completed=records,simultaneous_owner_count=1,production_platform_requests=0,
                  publication=final['publication'],changed_shandong_digest=changed,results_unchanged=True)


def catalog_case(win, out, report):
    from stockout_hub_service import Journal, create, preview
    from stockout_task import Bridge
    from stockout_common import digest
    from warehouse_stockout import Repository
    settings=out/'settings';fixture=read_json(out/'receipts.json')
    journal=Journal(settings);entry=win.stockout_hub
    entry.enter_kind('warehouse')
    wait(lambda:entry.page is not None and not entry.worker)
    completed=[];acks=[];calls=[]
    def replay(bridge,payload):
        service=payload['service'];action=payload.get('action');values=payload.get('values',{})
        calls.append((service,action))
        if service=='jst_root':return str(settings/'jst_catalog_sync')
        if service=='release_jst':return True
        if service!='jst':raise AssertionError(service)
        if action=='sync.start':
            assert values['recover_only'] is True and values['operation_id']==fixture['operation_id']
            return {'batch_id':fixture['id'],'reused':True}
        if action=='sync.status':return {'batches':[fixture],'accounts':[i['account'] for i in fixture['items']],'running':False}
        if action=='sync.acknowledge_adoption':
            acks.append(values)
            return {}
        raise AssertionError(action)
    for option in ('modern','legacy','damaged-neighbor'):
        fixture=read_json(out/'receipts.json')
        wh=['河北仓']
        if option=='legacy':fixture['items'][0]['receipt'].pop('raw_rows')
        if option=='damaged-neighbor':
            fixture['items'].append(read_json(out/'bad-neighbor.json'))
            wh.append('山东仓')
        scope=preview(settings,'warehouse',wh)
        scope['day']='2026-11-27'
        wh_repo=Repository(settings)
        if wh_repo.path.is_file():
            with wh_repo.connect() as db:
                for key,snapshot in db.execute('SELECT warehouse,snapshot FROM current WHERE day=?',(scope['day'],)):
                    if key in wh:scope['publication_basis']['warehouse'][key]=snapshot
        scope['token']=digest({k:v for k,v in scope.items() if k!='token'})
        with patch('stockout_hub_service.today',return_value=scope['day']):
            rid=uuid.uuid4().hex
            create(journal,scope,trigger='schedule:2026-11-27:17:00:warehouse',run_id=rid,planned_at='2026-11-27T17:00:00+08:00')
        journal.change(rid,external={'catalog_operation':fixture['operation_id'],'catalog_owner':rid,
                                    'catalog_items':[{'warehouse':w,'expected_catalog_digest':None} for w in wh]})
        result=[]
        with patch.object(Bridge,'request',replay):
            entry.start('hub_collect',{'resume':rid},result.append,background=True)
            wait(lambda:not entry.worker and not entry.queued)
        assert result,journal.run(rid)
        run=result[0];validation=run['external']['catalog_validation']['河北仓']
        assert (validation['raw_rows'],validation['rows'],len(validation['quarantined']))==(4525,4494,31)
        assert '河北仓' in run['catalogs'] and set(run['catalogs'])=={'河北仓'}
        assert ('catalog:山东仓' in run['errors'])==(option=='damaged-neighbor')
        assert run['state']==('PARTIAL' if option=='damaged-neighbor' else 'COMPLETE'),run['errors']
        wh_repo=Repository(settings)
        with wh_repo.connect() as db:
            item=db.execute('SELECT s.rows,s.id FROM run_snapshots rs JOIN snapshots s ON rs.snapshot=s.id WHERE rs.run=?',
                            (run['warehouse_run'],)).fetchone()
            total=item[0]
            counted=db.execute("SELECT count(*) FROM facts WHERE snapshot=? AND status IN ('启用','备用','禁用')",
                               (item[1],)).fetchone()[0]
        assert total==counted==4494
        raw_path=out/(option+'-逐行校验.json');atomic_json(raw_path,validation)
        entry.page.grab().save(str(out/(option+'-缺货采集.png')))
        completed.append({'mode':option,'run_id':rid,'state':run['state'],'rows':[4525,4494,31],
                          'validation':str(raw_path),'errors':run['errors']})
    assert len(acks)==3 and all(a['item_id']==fixture['items'][0]['id'] for a in acks)
    report.update(originals=completed,controlled_calls=calls,controlled_acks=len(acks),production_platform_requests=0)


def warehouse_wait_case(win,out,report):
    from openpyxl import Workbook
    from catalog_sync_validation import validate
    from stockout_hub_service import Journal
    from stockout_task import Bridge
    from stockout_schedule_queue import Queue, SOURCES
    from stockout_common import file_hash
    from scheduled_replenishment import stamp
    from scheduled_wait import Wait

    root=out/'settings';catalog_root=root/'jst_catalog_sync'
    queue=Queue(root);journal=Journal(root)
    when=stamp().replace(second=0,microsecond=0)-timedelta(minutes=1)
    batches={};intents={};acks=[];blocked=True;busy_attempts=0
    def native(wh):
        ident='hb' if wh=='河北仓' else 'sd'
        where=catalog_root/'downloads'/ident/ident
        where.mkdir(parents=True,exist_ok=True)
        sheet=where/'archive.xlsx'
        b=Workbook();b.active.append(['商品编码','商品名称','分类','基本售价','出库箱规','商品状态','可用数','虚拟分类','商品标签'])
        b.active.append([ident,ident,'饮品',2,1,'启用',5,'',''])
        b.save(sheet);b.close()
        receipt=validate({'schema':1,'warehouse':wh,'file':str(sheet),'candidate':str(where/'candidate.json'),
                          'sha256':file_hash(sheet),'expected_rows':1})
        return {'id':ident,'items':[{'id':ident,'stage':'READY_TO_ADOPT','receipt':receipt,
                                   'account':{'warehouse':wh,'expectedCoid':ident,'expectedUid':'qa'},
                                   'native':{'sha256':receipt['source_sha256'],'nativeTaskRef':'known-'+ident,
                                             'scope':{'expectedRows':1,'coid':ident,'uid':'qa','exportedAt':stamp().isoformat()}}}]}
    files={wh:native(wh) for wh in ('山东仓','河北仓')}
    def replay(_bridge,payload):
        nonlocal busy_attempts
        service=payload['service'];action=payload.get('action');values=payload.get('values',{})
        if service=='jst_root':return str(catalog_root)
        if service=='release_jst':return True
        if service!='jst':raise AssertionError(service)
        if action=='sync.start':
            item,=values['items'];wh=item['warehouse']
            operation=values['operation_id']
            assert intents.setdefault(wh,operation)==operation
            if blocked and wh=='山东仓':
                busy_attempts+=1
                raise Wait('BUSY','山东仓原会话占用')
            batch=files[wh];reused=batch['id'] in batches
            batches[batch['id']]=batch
            return {'batch_id':batch['id'],'reused':reused}
        if action=='sync.status':
            batch=batches[values['batch_id']]
            return {'batches':[batch],'accounts':[i['account'] for i in batch['items']],'running':False}
        if action=='sync.acknowledge_adoption':
            item=batches[values['batch_id']]['items'][0]
            item['adoption']=values['receipt'];acks.append(item['id'])
            return {}
        raise AssertionError(action)
    def saved_accounts(*,include_batches):
        assert not include_batches
        return {'accounts':[dict(batch['items'][0]['account'],enabled=True,mappingVerified=True,
                                 expectedCompany='隔离公司'+wh) for wh,batch in files.items()]}
    with patch.object(Bridge,'request',replay),patch.object(win.scheduled.catalog_owner,'read_status',saved_accounts):
        queue.save(SOURCES[-1][0],{'enabled':True,'at':when.strftime('%H:%M'),'next_at':when.isoformat(),
                                   'mode':'warehouse','warehouses':['山东仓','河北仓']})
        win.stockout_hub.arm()
        def waiting():
            entries=queue.entries()
            if not entries or entries[0]['state']!='QUEUED' or not entries[0].get('next_check'):return False
            return set(journal.run(entries[0]['id'])['catalogs'])=={'河北仓'}
        wait(waiting)
        before=queue.entries()[0]
        assert busy_attempts>=1 and acks==['hb']
        ui=win.timed_workbench.open();ui.tabs.setCurrentIndex(2);ui.refresh_collections()
        ui.grab().save(str(out/'山东等待河北已保存.png'));ui.close()
        assert journal.run(before['id'])['waits']['catalog:山东仓']
        blocked=False
        wait(lambda:queue.entries()[0]['state']=='COMPLETE')
        after=queue.entries()[0]
        assert after['id']==before['id'] and after['epoch']>before['epoch']
        assert acks==['hb','sd'] and set(journal.run(after['id'])['catalogs'])==set(files)
    report.update(original_run_id=after['id'],warehouse_intents=intents,busy_attempts=busy_attempts,
                  controlled_acks=acks,session_conflict='controlled',production_platform_requests=0)


def start_smoke(app, win, args):
    out=Path(args[0]).resolve()
    marker=read_json(out/'synthetic.json')
    if (Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=out/'settings'
            or Path(os.environ['LOCALAPPDATA']).resolve()!=out/'localappdata'
            or marker.get('synthetic') is not True or marker.get('live_platform') is not False):
        raise ValueError('验收必须在独立资料目录运行')
    def run():
        report={'passed':False,'frozen':bool(getattr(sys,'frozen',False)),'mode':marker['mode'],'version':diagnostic()}
        win.jst_generator.timer.stop();win.aoxiang_workflows.timer.stop();win.timed_workbench.timer.stop()
        try:
            if marker['mode']=='writer':writer_case(win,out,report)
            elif marker['mode']=='catalog':catalog_case(win,out,report)
            elif marker['mode']=='warehouse':warehouse_wait_case(win,out,report)
            else:raise ValueError('未知验收范围')
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
        finally:
            atomic_json(out/'report.json',report)
            win._discard_close=True;win.job_dirty=False;win.close()
            QTimer.singleShot(600,lambda:app.exit(0 if report['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(500,run)
