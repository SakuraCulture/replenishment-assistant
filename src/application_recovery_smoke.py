"""Offline desktop acceptance of the actual watchdog and scheduled restart path."""
import os
import shutil
import sys
import traceback
import threading
from contextlib import contextmanager
from pathlib import Path

from stockout_common import atomic_json, read_json


def _interrupt_current_fixture():
    """Simulate abrupt death without running Qt or CRT shutdown callbacks."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    if not kernel.TerminateProcess(kernel.GetCurrentProcess(), 23):
        raise ctypes.WinError(ctypes.get_last_error())


class RecordedCollection:
    def __init__(self, out, manifest, pending):
        self.folder = out / 'controlled-aoxiang'
        self.path = out / 'platform-command.json'
        self.trace = out / 'platform-actions.json'
        self.config_log = out / 'configuration-reads.json'
        self.caller = threading.local()
        self.sources = manifest['files']
        self.pending = pending
        self.account = {'account_id': 'isolated', 'merchant_code': 'isolated'}

    def request(self, action, **values):
        from aoxiang_jobs import fingerprint
        events = read_json(self.trace) if self.trace.exists() else []
        atomic_json(self.trace, events + [action])
        if action == 'configuration':
            reads=read_json(self.config_log) if self.config_log.exists() else []
            atomic_json(self.config_log,reads+[self.caller.purpose])
            return {'configured': True, 'enabled': True, 'account_binding': self.account, 'store_mapping_version': '0'*64,
                    'targets': [{'buyerWarehouseCode': f['warehouse_code'], 'mappingVerifiedAt': 'fixture'} for f in self.sources]}
        if action == 'reserve':
            assert not self.path.exists(), 'A prior reserve must be read back instead of submitted'
            command = values['command']
            cid = command['command_id']
            folder = self.folder / 'component-state' / 'command-files' / cid
            folder.mkdir(parents=True)
            items = []
            for index, source in enumerate(self.sources):
                code, digest = source['warehouse_code'], source['sha256']
                if self.pending and code == 'B':
                    items.append({'index': index, 'warehouse_code': code, 'state': 'NEEDS_REVIEW', 'run_id': 'run-' + code,
                                  'result': None, 'error': {'code': 'SUBMISSION_UNKNOWN', 'message': '原导出受理待核'}})
                    continue
                path = folder / f'{index}-{digest}.xlsx'
                shutil.copyfile(source['file'], path)
                result = {**source, 'file': str(path), 'run_id': 'run-' + code, 'account_binding': self.account,
                          'bytes': path.stat().st_size, 'task_id': 'original-' + code}
                items.append({'index': index, 'warehouse_code': code, 'state': 'SUCCEEDED',
                              'run_id': result['run_id'], 'task_id': result['task_id'], 'result': result})
            record = {'id': cid, 'request': command, 'fingerprint': fingerprint(command), 'sequence': 1,
                      'state': 'NEEDS_REVIEW' if self.pending else 'SUCCEEDED', 'items': items}
            atomic_json(self.path, record)
            return {'record': record}
        if action == 'status':
            if not self.path.exists():
                from aoxiang_client import ComponentError
                # This isolated component has no command until reserve. The
                # scheduler must query first when it resumes an incomplete link.
                prior = read_json(self.path.parent / 'checkpoint.json')
                assert prior['phase'] == 'AFTER_LINK' and prior['command_id'] == values['command_id']
                raise ComponentError('COMMAND_NOT_FOUND','隔离采集尚未派发')
            record = read_json(self.path)
            assert record['id'] == values['command_id']
            return record
        if action == 'collection.continue' and self.pending:
            from aoxiang_client import ComponentError
            raise ComponentError('COMMAND_TRANSITION', '原导出仍缺可靠回执')
        raise AssertionError(action)


def start_smoke(app, win, args):
    from PySide6.QtCore import QTimer
    from application_runtime import current
    from scheduled_smoke import RetryPlatforms, fixture
    from scheduled_replenishment import signature
    import work_repository as wr

    out = Path(args[0]).resolve()
    marker = read_json(out / 'synthetic.json')
    if (marker.get('synthetic') is not True or marker.get('live_platform') is not False
            or Path(os.environ.get('REPLENISHMENT_DATA_DIR', '')).resolve() != out / 'settings'
            or Path(os.environ.get('LOCALAPPDATA', '')).resolve() != out / 'localappdata'):
        raise ValueError('进程恢复验收必须使用独立资料目录')
    mode = marker['mode']
    pending = mode == 'receipt-pending'
    linked_crash = mode == 'after-link'
    locked = mode in ('wait-before-commit','wait-before-link','wait-twice')
    precommit = locked or mode == 'before-commit'
    session = current().process_recovery
    manager = win.scheduled
    win.jst_generator.timer.stop()
    win.aoxiang_workflows.timer.stop()
    win.timed_workbench.timer.stop()
    status_path = session.folder / (session.owner['session'] + '.json')
    report = {'passed': False, 'frozen': bool(getattr(sys, 'frozen', False)), 'mode': mode}
    start_path = out / 'started.json'
    if not start_path.exists():
        atomic_json(start_path, {'pid': os.getpid(), 'status_path': str(status_path)})

    def finish(error=None):
        report.update(passed=error is None, pid=os.getpid(), restart_attempt=session.owner['attempt'])
        if error:
            report['error'] = error
        atomic_json(out / 'report.json', report)
        win._discard_close = True
        win.job_dirty = False
        win.close()

    if mode in ('stockout-queued','stockout-claimed'):
        from datetime import datetime
        from unittest.mock import patch
        from stockout_common import TZ
        from stockout_hub_schedule import due
        from stockout_hub_service import Journal,create,preview
        from stockout_schedule_queue import Queue,SOURCES
        from stockout_task import Bridge
        entry=win.stockout_hub;queue=Queue(out/'settings');journal=Journal(out/'settings')
        progress=[]
        def controlled(_self,payload):
            assert payload.get('service')=='jst' and payload.get('action')=='sync.start',payload.get('action')
            progress.append(payload['values']['operation_id'])
            raise ValueError('隔离替身：平台未连接，停在原采集待核')
        def queue_case():
            if not session.restarted:
                try:
                    clock=datetime.now(TZ);when=clock.replace(second=0,microsecond=0)
                    queue.save(SOURCES[-1][0],{'enabled':True,'at':when.strftime('%H:%M'),'next_at':when.isoformat(),
                                              'mode':'warehouse','warehouses':['山东仓']})
                    with patch.object(entry,'busy',return_value=True):due(entry,clock);due(entry,clock)
                    queued,=queue.entries()
                    assert queued['state']=='QUEUED'
                    if mode=='stockout-claimed':
                        queued=queue.claim();request=queued['request']
                        create(journal,preview(out/'settings',request['mode'],request['warehouses']),trigger=request['trigger'],run_id=queued['id'])
                        journal.change(queued['id'],state='COMPLETE')
                    atomic_json(out/'checkpoint.json',{'row':queued,'pid':os.getpid()});_interrupt_current_fixture()
                except Exception:finish(traceback.format_exc())
                return
            replacement=patch.object(Bridge,'request',controlled);replacement.start()
            # Only the isolated local store for this fixture is attested. Keep
            # the normal dispatch preflight and stop at the first JST request.
            saved=patch.object(manager.catalog_owner,'read_status',return_value={'accounts':[{
                'warehouse':'山东仓','expectedCompany':'离线验收','expectedCoid':'qa','expectedUid':'qa',
                'mappingVerified':True,'enabled':True}]})
            saved.start()
            def verify_queue():
                terminal='PARTIAL' if mode=='stockout-queued' else 'COMPLETE'
                try:
                    row,=queue.entries()
                    if row['state']!=terminal or entry.worker:return
                    timer.stop();prior=read_json(out/'checkpoint.json')
                    assert row['id']==prior['row']['id'] and row['epoch']>prior['row']['epoch']
                    original,=journal.recent()
                    assert original['id']==row['id'] and len(progress)==(1 if mode=='stockout-queued' else 0)
                    app_page=win.timed_workbench.open();app_page.tabs.setCurrentIndex(2)
                    assert any(r[4]==row['id'] for r in app_page.collect_rows)
                    app_page.grab().save(str(out/'采集队列恢复.png'));app_page.close()
                    report.update(original_main_pid=prior['pid'],original_run_id=row['id'],epoch=row['epoch'],state=terminal,
                                  controlled_preflight_count=len(progress),production_platform_submissions=0)
                    saved.stop();replacement.stop();finish()
                except Exception:
                    timer.stop();saved.stop();replacement.stop();finish(traceback.format_exc())
            timer=QTimer(win);timer.setInterval(200);timer.timeout.connect(verify_queue);timer.start();entry.ensure_watch()
            def expired():
                if timer.isActive():
                    timer.stop()
                    saved.stop()
                    replacement.stop()
                    finish('隔离缺货任务未在时限内恢复：'+str(queue.entries()))
            QTimer.singleShot(60000,win,expired)
        QTimer.singleShot(0,queue_case)
        return

    def set_backend(catalogs, manifest):
        collection = RecordedCollection(out, manifest, pending)
        class ObservedPlatforms(RetryPlatforms):
            def check_saved(self, basis, progress):
                collection.caller.purpose='binding'
                return super().check_saved(basis,progress)
            def sales(self, runner, basis):
                collection.caller.purpose='export'
                return super().sales(runner,basis)
        manager.platform = lambda cancel: ObservedPlatforms(manager.repo, catalogs, manifest, cancel, {'calls': []}, collection)

    def local_jobs():
        from contextlib import closing
        import sqlite3
        path=out/'settings/aoxiang/jobs.sqlite3'
        if not path.is_file():
            return []
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            return [list(r) for r in db.execute('SELECT id,state,sequence FROM ax_jobs ORDER BY rowid')]

    def complete():
        # This is a read-only assertion probe. A running writer is not a
        # failed recovery. In particular, never close the GUI from the probe
        # while the worker is committing a store result.
        if manager.worker or manager.publisher:
            return
        try:
            prior = read_json(out / 'checkpoint.json')
            run = manager.repo.get(prior['run_id'])
            if not pending and run['state']=='REVIEW':
                raise AssertionError(run['message'])
            if run['state'] != ('REVIEW' if pending else 'COMPLETE'):
                return
            stores = [entry['state'] for entry in run['stores']]
            assert stores == ['READY', 'FAILED' if pending else 'READY'] and run['external']['ax'] == prior['command_id']
            a=manager.repo.value(run['id'],'result:A')
            compared=signature([a['rows'],a['summary']['amount']]) if precommit else signature(a)
            if not linked_crash:
                assert compared==prior['result_a']
            with manager.repo.db() as db:
                assert db.execute("SELECT count(*) FROM scheduled_values WHERE run_id=? AND name='result:A'",
                                  (run['id'],)).fetchone()[0]==1
            assert (manager.repo.value(run['id'], 'result:B') is None) == pending
            actions = read_json(out / 'platform-actions.json')
            assert actions.count('reserve') == 1
            jobs=local_jobs()
            assert len(jobs)==1 and jobs[0][0]==prior['command_id'] and jobs[0][2]>0,jobs
            assert jobs[0][1]==('NEEDS_REVIEW' if pending else 'SUCCEEDED') and not run.get('ax_registration')
            report['local_jobs']=jobs
            # Match every wait to its actual attempt. A lock before any
            # configuration read and a later registration rollback can occur
            # on the same task. Never infer request counts from the first wait.
            waits=read_json(out/'write-waits.json') if (out/'write-waits.json').exists() else []
            reads=read_json(out/'configuration-reads.json')
            attempts=read_json(out/'link-attempts.json')
            assert attempts[-1]['command_id']==run['external']['ax']
            assert len({a['epoch'] for a in attempts})==len(attempts)
            expected_reads=[]
            waiting_epochs=set()
            for index,wait in enumerate(waits,1):
                assert wait['id']==run['id'] and wait['state']=='WAITING' and wait['wait_code']=='WAIT_WRITE_LOCK'
                assert wait['automatic_retry']==index and wait['epoch'] not in waiting_epochs
                assert wait['next_check'][11:19] in wait['message'] and '自动复查' in wait['message']
                waiting_epochs.add(wait['epoch'])
                if wait['external'].get('ax'):
                    assert wait['external']['ax']==run['external']['ax']
                    continue
                if any(a['epoch']==wait['epoch'] for a in attempts):
                    expected_reads.append('export')
                assert wait['local_jobs']==[] and wait['actions']==['configuration']*len(expected_reads),wait
                assert wait['reads']==expected_reads,wait
                expected_reads.append('binding')
            assert all(a['epoch'] in waiting_epochs for a in attempts[:-1])
            expected_reads.append('export')
            assert reads==expected_reads,(reads,expected_reads)
            expected=['configuration']*len(expected_reads)
            report.update(write_waits=waits,configuration_sources=reads,link_attempts=attempts)
            if linked_crash:
                assert prior['phase']=='AFTER_LINK' and not prior['local_jobs']
                expected.append('status')
            expected.append('reserve')
            assert actions[:len(expected)]==expected and actions.count('configuration')==expected.count('configuration'),actions
            report['actions']=actions
            report['configuration_reads']=actions.count('configuration')
            if locked:
                rollback=read_json(out/'busy-rollback.json')
                delay,=[w for w in waits if w['epoch']==rollback['epoch']]
                assert delay['id']==run['id'] and delay['state']=='WAITING' and delay['wait_code']=='WAIT_WRITE_LOCK'
                assert delay['epoch']<prior['epoch']<run['epoch'] and not delay['external']
                if mode=='wait-before-commit':
                    assert delay['reads']==[]
                else:
                    assert delay['reads'][-1]=='export'
                    assert any(a['command_id']==rollback['command_id'] and a['epoch']==delay['epoch'] for a in attempts[:-1])
                if mode=='wait-twice':
                    early=read_json(out/'basis-rollback.json')
                    assert not early['committed'] and early['run_id']==run['id']
                    assert waits[0]['epoch']==early['epoch']<delay['epoch'] and not waits[0]['reads']
                    assert len(waits)>=2 and reads[-3:]==['export','binding','export']
                atomic_json(out/'write-wait.json',delay)
                assert delay['next_check'][11:19] in delay['message'] and '自动复查' in delay['message']
                report.update(write_wait=delay,precommit_epoch=prior['epoch'],recovered_epoch=run['epoch'])
            if linked_crash:
                assert actions[-3:]==['status','reserve','status'],actions
            elif pending:
                assert actions.count('status') > prior['status_count']
                assert actions.count('collection.continue') == 1
                assert '受理待核' in run['stores'][1]['message']
            else:
                assert actions.count('status') == prior['status_count'], '已验收的完整原任务文件可直接续算'
            assert win.work_repository.list_jobs() == [] and win.orders.list() == []
            from application_processes import kernel_state
            children=[{**worker,**kernel_state(worker['pid'])} for worker in prior['workers']]
            assert (children or linked_crash) and all(w['state']=='EXITED' for w in children),children
            report.update(original_children=children)
            report.update(original_main_pid=prior['pid'], run_id=run['id'], platform_command=run['external']['ax'],
                          completed=[1, 1 if pending else 2], reserve_calls=actions.count('reserve'),
                           original_result_preserved=not (precommit or linked_crash), pending_receipt_retained=pending,
                           uncommitted_result_absent_on_restart=precommit or linked_crash,
                           status_lookups_after_restart=actions.count('status')-prior['status_count'])
            win.grab().save(str(out / '恢复后的工作台.png'))
            timer.stop()
            finish()
        except Exception as error:
            from sqlite_write import is_busy
            if is_busy(error):
                # Only retry the read. The original watchdog deadline, request
                # count, complete row checks and result digests remain in force.
                report['busy_observations']=report.get('busy_observations',0)+1
                return
            timer.stop()
            finish(traceback.format_exc())

    def active_workers():
        from multiprocessing import active_children
        return [{'pid':p.pid,'name':p.name} for p in active_children() if p.is_alive()]

    def first_run():
        try:
            plan, catalogs, manifest = fixture(out / 'settings')
            (out / 'frozen.txt').write_text(wr.dumps({'catalogs': catalogs, 'manifest': manifest}), 'utf-8')
            set_backend(catalogs, manifest)
            run = manager.repo.manual({'name': '异常续作样本', 'plan_id': plan['id'], 'plan_name': plan['name'],
                                       'stores': plan['stores'], 'kind': 'weekly', 'weekdays': list(range(7)),
                                       'time': '06:00', 'workers': 1, 'enabled': False, 'reuse_verified_bindings': True})
            save = manager.repo.save_value
            def crash_after_first_result(rid, name, value, epoch, **options):
                save(rid, name, value, epoch, **options)
                store=options.get('store')
                if rid == run['id'] and store == 'A':
                    original = manager.repo.get(rid)
                    assert original['state'] == 'RUNNING' and manager.repo.value(rid, 'result:B') is None
                    atomic_json(out / 'checkpoint.json', {'run_id': rid, 'command_id': original['external']['ax'],
                                'result_a': signature(manager.repo.value(rid, 'result:A')), 'pid': os.getpid(),'workers':active_workers(),
                                'status_count': read_json(out / 'platform-actions.json').count('status')})
                    _interrupt_current_fixture()
            link=manager.repo.link_export
            attempts=[]
            def trace_link(rid,epoch,registration):
                assert rid==run['id']
                attempts.append({'epoch':epoch,'command_id':registration['command']['command_id']})
                atomic_json(out/'link-attempts.json',attempts)
                return link(rid,epoch,registration)
            manager.repo.link_export=trace_link
            if mode in ('wait-before-link','wait-twice','after-link'):
                attempted=threading.Event()
                def interrupt_link(rid, epoch, registration):
                    if attempted.is_set():
                        return trace_link(rid,epoch,registration)
                    attempted.set()
                    assert rid==run['id'] and not local_jobs()
                    if linked_crash:
                        trace_link(rid,epoch,registration)
                        current_run=manager.repo.get(rid)
                        cid=current_run['external']['ax']
                        assert current_run['ax_registration']==registration
                        assert cid==registration['command']['command_id'] and not (out/'platform-command.json').exists()
                        atomic_json(out/'checkpoint.json',{'run_id':rid,'epoch':epoch,'command_id':cid,
                            'pid':os.getpid(),'workers':active_workers(),'local_jobs':local_jobs(),
                            'status_count':0,'phase':'AFTER_LINK'})
                        _interrupt_current_fixture()
                    import sqlite3
                    from contextlib import closing
                    from sqlite_write import CommitBusy
                    with closing(sqlite3.connect(manager.repo.path)) as reader:
                        reader.execute('BEGIN')
                        assert reader.execute('SELECT state FROM scheduled_runs WHERE id=?',(rid,)).fetchone()==('RUNNING',)
                        try:trace_link(rid,epoch,registration)
                        except CommitBusy:
                            assert not local_jobs() and not manager.repo.get(rid)['external']
                            atomic_json(out/'busy-rollback.json',{'run_id':rid,'epoch':epoch,'committed':False,
                                'command_id':registration['command']['command_id'],'local_jobs':local_jobs()})
                            raise
                        raise AssertionError('合成读锁未阻断采集登记')
                manager.repo.link_export=interrupt_link
            if precommit:
                original_db=manager.repo.db
                writing=threading.local()
                contention=threading.Event()
                def mark_first_result(rid,name,value,epoch,**options):
                    if mode in ('wait-before-commit','wait-twice') and rid==run['id'] and name=='basis' and not contention.is_set():
                        import sqlite3
                        from contextlib import closing
                        from sqlite_write import CommitBusy
                        # Force an actual rollback-journal reader across this
                        # transaction. Let the normal scheduler do all retries.
                        contention.set()
                        with closing(sqlite3.connect(manager.repo.path)) as reader:
                            reader.execute('BEGIN')
                            assert reader.execute('SELECT state FROM scheduled_runs WHERE id=?',(rid,)).fetchone()==('RUNNING',)
                            try:save(rid,name,value,epoch,**options)
                            except CommitBusy:
                                assert not reader.execute("SELECT 1 FROM scheduled_values WHERE run_id=? AND name='basis'",(rid,)).fetchone()
                                target='basis-rollback.json' if mode=='wait-twice' else 'busy-rollback.json'
                                atomic_json(out/target,{'run_id':rid,'epoch':epoch,'committed':False})
                                raise
                            raise AssertionError('合成读锁未阻断本次提交')
                    writing.business_result=value if rid==run['id'] and name=='result:A' else None
                    try:return save(rid,name,value,epoch,**options)
                    finally:writing.business_result=None
                @contextmanager
                def crash_before_commit(write=False,**options):
                    with original_db(write,**options) as db:
                        yield db
                        value=getattr(writing,'business_result',None)
                        if write and value is not None:
                            rid=run['id'];original=manager.repo._get(db,rid)
                            assert db.in_transaction and db.execute(
                                "SELECT count(*) FROM scheduled_values WHERE run_id=? AND name='result:A'",(rid,)).fetchone()[0]==1
                            atomic_json(out/'checkpoint.json',{'run_id':rid,'epoch':original['epoch'],'command_id':original['external']['ax'],
                                        'result_a':signature([value['rows'],value['summary']['amount']]),'pid':os.getpid(),'workers':active_workers(),
                                        'status_count':read_json(out/'platform-actions.json').count('status'),'phase':'BEFORE_COMMIT'})
                            _interrupt_current_fixture()
                manager.repo.db=crash_before_commit
                manager.repo.save_value=mark_first_result
            else:manager.repo.save_value=crash_after_first_result
            manager.start(run)
            def unexpected_finish():
                if manager.worker is None and not (out / 'checkpoint.json').exists():
                    try:
                        current_run=manager.repo.get(run['id'])
                    except Exception as error:
                        from sqlite_write import is_busy
                        if is_busy(error):
                            QTimer.singleShot(250,unexpected_finish)
                        else:
                            finish(traceback.format_exc())
                        return
                    if current_run['state']=='WAITING' and current_run.get('wait_code')=='WAIT_WRITE_LOCK':
                        # A persisted retry is not a worker failure. It may
                        # continue only via the regular timer on this run ID.
                        path=out/'write-waits.json'
                        seen=read_json(path) if path.exists() else []
                        if not seen or seen[-1]['epoch']!=current_run['epoch']:
                            trace=out/'platform-actions.json'
                            configs=out/'configuration-reads.json'
                            wait={k:current_run[k] for k in
                                ('id','epoch','state','wait_code','automatic_retry','updated','next_check','message','external')}
                            wait.update(local_jobs=local_jobs(),actions=read_json(trace) if trace.exists() else [],
                                        reads=read_json(configs) if configs.exists() else [])
                            atomic_json(path,seen+[wait])
                            atomic_json(out/'write-wait.json',wait)
                    else:
                        finish(f"原运行未达到模拟崩溃断点：{current_run['message']}")
                        return
                QTimer.singleShot(250,unexpected_finish)
            QTimer.singleShot(250,unexpected_finish)
        except Exception:
            finish(traceback.format_exc())

    def initial():
        if not status_path.is_file() or read_json(status_path)['state'] != 'WATCHING' or not manager.recovered:
            return
        timer.stop()
        if mode == 'normal-close':
            finish()
        elif mode == 'crash-loop':
            _interrupt_current_fixture()
        elif mode == 'disabled':
            action = next(a for bar in win.menuBar().actions() if bar.menu()
                          for a in bar.menu().actions() if a.text() == '崩溃后自动重启')
            action.trigger()
            assert not session.enabled()
            _interrupt_current_fixture()
        elif mode in ('scheduled', 'receipt-pending', 'before-commit','wait-before-commit','wait-before-link','wait-twice','after-link'):
            first_run()

    timer = QTimer(win)
    timer.setInterval(100)
    QTimer.singleShot(75000,win,lambda:finish('进程恢复验收超时'))
    if session.restarted:
        if mode == 'crash-loop':
            QTimer.singleShot(200, _interrupt_current_fixture)
        else:
            if precommit or linked_crash:
                prior=read_json(out/'checkpoint.json')
                if manager.repo.value(prior['run_id'],'result:A') is not None:
                    finish('重启后发现未提交结果')
                    return
            frozen = wr.loads((out / 'frozen.txt').read_text('utf-8'))
            set_backend(frozen['catalogs'], frozen['manifest'])
            timer.timeout.connect(complete)
            timer.start()
    else:
        timer.timeout.connect(initial)
        timer.start()
