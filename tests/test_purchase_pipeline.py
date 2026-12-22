"""Durable workflow scheduling, explicit rebuild scope, no real platform/data."""
import copy
import json
import sys
import tempfile
import threading
import sqlite3
import unittest
from pathlib import Path
from contextlib import ExitStack,closing
from unittest.mock import patch

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/p) for p in ('src','tests')]
from test_aoxiang_workflows import head
from aoxiang_workflows import Workflows
from aoxiang_workflow_runner import Runner
from runtime_support import Cancelled
from aoxiang_upload_pipeline import RETRY_DELAYS


class Platform:
    def __init__(self,ids,*,pending=0,unknown=(),fail=(),cancel=None):
        self.records={i:{'id':i,'state':'RESERVED','uploadAttempted':False,'taskId':None,'error':None,'active':False} for i in ids}
        self.events=[];self.uploads=[];self.inflight=set();self.maximum=0;self.pending=pending;self.checks={};self.unknown=set(unknown);self.fail=set(fail);self.cancel=cancel
        for i in unknown:self.records[i].update(state='NEEDS_REVIEW',uploadAttempted=True)
    def request(self,action,**values):
        if action=='configuration':return {'configured':True,'enabled':True,'purchase_pipeline':True}
        i=values['purchase_id'];r=self.records[i]
        if action=='purchase.status':return copy.deepcopy(r)
        if action=='purchase.submit':
            if not r['uploadAttempted']:
                self.uploads.append(i);self.events.append(('upload',i));self.inflight.add(i);self.maximum=max(self.maximum,len(self.inflight))
                r.update(state='ACCEPTED',uploadAttempted=True,taskId='TASK-'+i)
            if self.cancel:self.cancel.set()
            return copy.deepcopy(r)
        if action in ('purchase.start','purchase.verify'):
            self.events.append(('observe',i));self.checks[i]=self.checks.get(i,0)+1
            if i in self.fail:r.update(state='NEEDS_REVIEW',error={'code':'IMPORT_TASK_PARTIAL','message':'合成部分失败'});self.inflight.discard(i)
            elif self.checks[i]<=(self.pending.get(i,0) if isinstance(self.pending,dict) else self.pending):r.update(state='ACCEPTED',error={'code':'TASK_PENDING','message':'合成处理中'})
            else:r.update(state='BOUND',error=None,binding={'orderId':'PO-'+i});self.inflight.discard(i)
            return copy.deepcopy(r)
        if action=='purchase.pause':return copy.deepcopy(r)
        raise AssertionError(action)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.now=1000
        self.store=Workflows(self.root,clock=lambda:self.now);self.stack=ExitStack()
        self.stack.enter_context(patch('aoxiang_upload_pipeline.require_orders'))
        self.stack.enter_context(patch('aoxiang_upload_pipeline.validate_for_upload'))
        self.stack.enter_context(patch('aoxiang_upload_pipeline.Directory'))
    def tearDown(self):self.stack.close();self.tmp.cleanup()
    def batch(self,count=3,limit=2):
        prep=self.store.prepare([head(i) for i in range(count)])
        for n in range(count):
            self.store.update(prep['id'],position=n,changes={'state':'PREPARED','package':{'id':'p'+str(n),'package_file':'unused','package_sha256':'a'*64,'plan_file':'unused','plan_sha256':'b'*64},'summary':{'amount':'1'}})
        ready=self.store.update(prep['id'],state='READY')
        return self.store.upload(prep['id'],list(range(count)),ready['sequence'],max_inflight=limit)
    def run_batch(self,job,client,*,cancel=None):
        return Runner(self.store,client,self.root,self.root/'unused-isolated.sqlite3',cancel=cancel or threading.Event(),delay=.001).run(job['id'])

    def run_due_passes(self, job, client):
        out = self.run_batch(job, client)
        for _ in range(1 + sum(map(len, RETRY_DELAYS.values()))):
            if out['state'] != 'QUEUED':
                return out
            self.assertGreater(out['next_poll_at'], self.now)
            self.now = out['next_poll_at']
            out = self.run_batch(out, client)
        self.fail('Automatic retry did not terminate')

    def test_disconnect_after_acceptance_and_during_lookup_never_resubmits(self):
        from aoxiang_client import ComponentError
        job=self.batch(2);p=Platform(['p0','p1']);original=p.request
        raw=[];lost=set()
        def request(action,**values):
            pid=values.get('purchase_id')
            raw.append((action,pid))
            if action=='purchase.submit' and pid=='p0':
                original(action,**values);lost.add(pid)
                raise ComponentError('RESPONSE_UNKNOWN','lost reply')
            if action=='purchase.status' and pid in lost:
                lost.remove(pid);raise ComponentError('COMPONENT_EXITED','fixture')
            if action=='purchase.start' and pid=='p1' and raw.count((action,pid))==1:
                raise ComponentError('COMPONENT_DISCONNECTED','lost verification')
            if action=='purchase.start':
                self.assertEqual(values['expected_task_id'],'TASK-'+pid)
            return original(action,**values)
        p.request=request
        done=self.run_due_passes(job,p)
        self.assertEqual(done['state'],'COMPLETED')
        self.assertEqual([x[1] for x in raw if x[0]=='purchase.submit'],['p0','p1'])
        self.assertTrue(all(i['state']=='BOUND' for i in done['items']))

    def unsent_component_record(self, n):
        folder = self.root/'component-state'
        folder.mkdir(exist_ok=True)
        id = 'p'+str(n)
        payload = {'id':id,'intent':{'basis':head(n)},'state':'RESERVED','uploadAttempted':False}
        with closing(sqlite3.connect(folder/'state.sqlite')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS purchase_creates(id TEXT PRIMARY KEY,state TEXT,platform_order TEXT,payload TEXT)')
            db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)',(id,'RESERVED',None,json.dumps(payload)))

    def test_paused_verification_rechecks_accepted_scope_without_dispatch(self):
        job = self.batch(21)
        for n in range(21):
            self.store.update(job['id'], position=n, changes={
                'state':'REVIEW','error':{'code':'PURCHASE_STATE_IMMUTABLE','message':'不能修改采购冻结依据'},
                'purchase_observation':{'taskId':'original-'+str(n),'uploadAttempted':True}})
        job = self.store.update(job['id'], state='COMPLETED_WITH_ERRORS')
        ids = [i['item_id'] for i in job['items']]
        self.store.queue_verification(job['id'],ids[7:])
        paused = self.store.update(job['id'], state='PAUSED', verification_resume_at=1)
        self.store = Workflows(self.root,clock=lambda:self.now)
        resumed = self.store.recover_original(job['id'],paused['sequence'],[i['key'] for i in paused['items']])
        self.assertEqual(resumed['verification_queue'],ids)
        self.assertTrue(resumed['verification_only'])
        self.assertNotIn('verification_resume_at',resumed)
        self.assertEqual(resumed['items'],paused['items'])
        self.store.update(job['id'],position=0,changes={'purchase_observation':{},'state':'PENDING'})
        paused = self.store.update(job['id'],state='PAUSED',verification_queue=ids[7:])
        selected = self.store.recover_original(job['id'],paused['sequence'],[paused['items'][n]['key'] for n in (0,2,10)])
        self.assertEqual(selected['verification_queue'],[ids[2],ids[10]])
        self.assertEqual(selected['items'],paused['items'])

    def test_original_lookup_queue_survives_claim_finish_and_restart(self):
        job = self.batch(3)
        for index in range(3):
            self.store.update(job['id'], position=index, changes={'state':'REVIEW'})
        job = self.store.update(job['id'], state='COMPLETED_WITH_ERRORS')
        a,b,c = [row['item_id'] for row in job['items']]
        for key in (a,b,a):
            self.store.queue_verification(job['id'], [key])
        self.assertEqual(self.store.next_queued()['verification_queue'], [a,b])
        running = self.store.claim(job['id'])
        self.store.settle_verification(job['id'], a, running['execution_token'], {'state':'BOUND','result':{'binding':{'orderId':'PO-A'}}})
        self.store.settle_verification(job['id'], b, running['execution_token'], {'state':'BOUND','result':{'binding':{'orderId':'PO-B'}}})
        self.store.queue_verification(job['id'], [c])  # accepted just before worker finishes
        self.store.finish_upload(job['id'], running['execution_token'], 'COMPLETED', verification=True)
        self.assertEqual(self.store.next_queued()['verification_queue'], [c])
        self.store.claim(job['id'])  # simulate abrupt close during the next lookup
        self.store = Workflows(self.root, clock=lambda:self.now)
        self.store.recover()
        platform = Platform(['p2'])
        platform.records['p2'].update(state='ACCEPTED',uploadAttempted=True,taskId='TASK-C')
        base_request = platform.request
        def check(action, **values):
            if action == 'purchase.verify':
                platform.events.append(('verify',values['purchase_id']))
                platform.records['p2'].update(state='BOUND',binding={'orderId':'PO-C','status':'待入库'})
                return {}
            return base_request(action,**values)
        platform.request=check
        with patch('aoxiang_upload_pipeline.original_units',return_value={'0001':'件'}):
            result=self.run_batch(job,platform)
        self.assertEqual(platform.events,[('verify','p2')])
        self.assertEqual(platform.uploads,[])
        self.assertEqual(result['verification_queue'],[])
        self.assertEqual([r['result']['binding']['orderId'] for r in result['items']],['PO-A','PO-B','PO-C'])

    def test_original_lookup_of_missing_task_does_not_detect_a_new_upload(self):
        job=self.batch(1)
        job=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS',position=0,changes={'state':'REVIEW'})
        self.store.queue_verification(job['id'],[job['items'][0]['item_id']])
        platform=Platform(['p0'])
        result=self.run_batch(job,platform)
        self.assertEqual(platform.events,[])
        self.assertEqual(result['items'][0]['error']['code'],'SUBMISSION_UNKNOWN')
    def test_verify_stale_template_precheck_preserves_action_without_upload(self):
        from aoxiang_purchase_messages import template_refresh_needed, item_message
        job=self.batch(1)
        job=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS',position=0,
                              changes={'state':'REVIEW','error':{'code':'SUBMISSION_UNKNOWN'}})
        self.store.queue_verification(job['id'],[job['items'][0]['item_id']])
        platform=Platform(['p0'])
        platform.records['p0'].update(state='FAILED_PRECHECK',error={'code':'PURCHASE_TEMPLATE_STALE'})
        item=self.run_batch(job,platform)['items'][0]
        self.assertEqual(platform.events,[])
        self.assertTrue(template_refresh_needed(item))
        self.assertIn('更新本单预览',item_message(item,'upload'))
        self.assertFalse(template_refresh_needed({**item,'submission_unresolved':True}))
        for evidence in ({'taskId':'TASK-1'},{'orderId':'PO1'},{'uploadAttempted':True},
                         {'additionalTaskIds':['old']},{'candidateOrderId':'maybe'},{'confirmedImportRequests':1}):
            self.assertFalse(template_refresh_needed({**item,'purchase_observation':{
                **item['purchase_observation'],**evidence}}),evidence)

    def test_final_rebuild_rejects_wrong_scope_or_late_evidence_despite_unsent_flag(self):
        job=self.batch(1)
        original=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS')
        before=self.store.list()
        self.unsent_component_record(0)
        for extra in ({'intent':{'basis':head(1)}},{'taskId':'TASK'},{'candidateOrderId':'PO'},
                      {'verification':{'orderId':'PO'}},{'confirmedImportRequests':1}):
            record={'id':'p0','state':'RESERVED','uploadAttempted':False,'intent':{'basis':head(0)},**extra}
            with closing(sqlite3.connect(self.root/'component-state/state.sqlite')) as db,db:
                db.execute('UPDATE purchase_creates SET payload=? WHERE id=?',(json.dumps(record),'p0'))
            with self.assertRaisesRegex(ValueError,'继续核对原采购'):
                self.store.rebuild_selected(job['id'],[head(0)['number']],original['sequence'],[head(0)])
            self.assertEqual(self.store.list(),before)

    def test_all_uploads_precede_first_observation_without_pending_cap(self):
        job=self.batch(9);client=Platform(['p'+str(n) for n in range(9)],pending=1)
        out=self.run_due_passes(job,client)
        self.assertEqual(out['state'],'COMPLETED');self.assertEqual(client.uploads,['p'+str(n) for n in range(9)]);self.assertEqual(client.maximum,9)
        self.assertEqual(client.events[:9],[('upload','p'+str(n)) for n in range(9)])
        self.assertEqual([i['result']['binding']['orderId'] for i in out['items']],['PO-p'+str(n) for n in range(9)])
    def test_unknown_or_partial_item_does_not_block_other_orders(self):
        job=self.batch();client=Platform(['p0','p1','p2'],unknown=['p0'],fail=['p1'])
        out=self.run_batch(job,client)
        self.assertEqual(out['state'],'COMPLETED_WITH_ERRORS');self.assertEqual([i['state'] for i in out['items']],['REVIEW','REVIEW','BOUND'])
        self.assertEqual(client.uploads,['p1','p2']);self.assertEqual(out['items'][0]['error']['code'],'SUBMISSION_UNKNOWN')

    def test_busy_verification_checks_same_receipt_after_other_orders_finish(self):
        job = self.batch()
        client = Platform(['p0','p1','p2'], fail=['p2'])
        request = client.request
        observed = []

        def one_busy_read(action, **values):
            if action == 'purchase.start' and values['purchase_id'] == 'p0':
                self.assertEqual(values['expected_task_id'], 'TASK-p0')
                observed.append('p0')
                if len(observed) == 1:
                    client.records['p0'].update(state='NEEDS_REVIEW', error={
                        'code':'ERR_SQLITE_ERROR', 'message':'database is locked'})
                    return {}
            return request(action, **values)

        client.request = one_busy_read
        deferred = self.run_batch(job, client)
        self.assertEqual([i['state'] for i in deferred['items']], ['ACCEPTED','BOUND','REVIEW'])
        self.assertEqual(client.uploads, ['p0','p1','p2'])
        self.assertEqual(deferred['items'][0]['purchase_observation']['taskId'], 'TASK-p0')
        self.now = deferred['next_poll_at']
        settled = self.run_batch(self.store.next_queued(), client)
        self.assertEqual([i['state'] for i in settled['items']], ['BOUND','BOUND','REVIEW'])
        self.assertEqual(settled['items'][1:], deferred['items'][1:])
        self.assertEqual(client.uploads, ['p0','p1','p2'])
        self.assertEqual(observed, ['p0','p0'])

    def test_local_database_read_retry_is_saved_even_while_source_is_locked(self):
        job = self.batch(1)
        source = self.root/'busy.sqlite3'
        client = Platform(['p0'])
        with closing(sqlite3.connect(source)) as db, db:
            db.execute('CREATE TABLE normal_orders(oid TEXT,day TEXT,store TEXT)')
            db.execute('INSERT INTO normal_orders VALUES(?,?,?)', (head(0)['oid'],head(0)['day'],head(0)['store']))
        self.store.business_path = source
        from aoxiang_order_guard import require_orders
        with patch('aoxiang_upload_pipeline.require_orders', side_effect=lambda path, items: require_orders(source, items)):
            with closing(sqlite3.connect(source)) as lock:
                lock.execute('BEGIN EXCLUSIVE')
                waiting = self.run_batch(job, client)
                self.assertEqual(waiting['items'][0]['purchase_retry']['mode'], 'prepare')
                self.assertEqual(waiting['items'][0]['error']['code'], 'LOCAL_DB_BUSY')
                self.assertEqual(client.uploads, [])
            self.now = waiting['next_poll_at']
            settled = self.run_batch(self.store.next_queued(), client)
        self.assertEqual(settled['state'], 'COMPLETED')
        self.assertEqual(client.uploads, ['p0'])

    def test_retry_of_proven_precheck_refusal_does_not_replay_an_unknown_upload(self):
        job = self.batch(2)
        client = Platform(['p0','p1'])
        request = client.request
        calls = []
        lock = {'code':'ERR_SQLITE_ERROR','message':'database is locked'}

        def one_lock(action, **values):
            pid = values.get('purchase_id')
            if action == 'purchase.submit':
                calls.append(pid)
                if calls.count(pid) == 1:
                    client.records[pid].update(error=lock)
                    if pid == 'p0':
                        client.records[pid]['state'] = 'FAILED_PRECHECK'
                    else:
                        client.records[pid].update(state='NEEDS_REVIEW', uploadAttempted=True)
                    return {}
            return request(action, **values)

        client.request = one_lock
        result = self.run_due_passes(job, client)
        self.assertEqual(calls, ['p0','p1','p0'])
        self.assertEqual(client.uploads, ['p0'])
        self.assertEqual([i['state'] for i in result['items']], ['BOUND','REVIEW'])
        self.assertEqual(result['items'][1]['error']['code'], 'SUBMISSION_UNKNOWN')

    def test_manual_verification_of_legacy_batch_also_retries_without_upload(self):
        job = self.batch(1)
        client = Platform(['p0'])
        client.records['p0'].update(state='ACCEPTED', uploadAttempted=True, taskId='TASK-p0')
        job = self.store.update(job['id'], state='COMPLETED_WITH_ERRORS', position=0, changes={'state':'REVIEW'})
        self.store.queue_verification(job['id'], [job['items'][0]['item_id']])
        request = client.request
        checks = []

        def verify(action, **values):
            if action == 'purchase.verify':
                checks.append(values['purchase_id'])
                if len(checks) == 1:
                    client.records['p0'].update(error={'code':'PURCHASE_NOT_UNIQUE','details':{'orderIds':[]}})
                    return {}
            return request(action, **values)

        client.request = verify
        with patch('aoxiang_upload_pipeline.original_units', return_value={}):
            result = self.run_due_passes(job, client)
        self.assertEqual(result['state'], 'COMPLETED')
        self.assertEqual(client.uploads, [])
        self.assertEqual(checks, ['p0','p0'])

    def test_expired_wait_releases_session_and_can_finish_on_manual_read(self):
        job=self.batch(2);client=Platform(['p0','p1'],pending=999)
        deferred=self.run_batch(job,client)
        self.assertEqual(deferred['state'],'QUEUED')
        self.assertIsNone(self.store.next_queued())
        other=self.store.prepare([head(9)])
        self.assertEqual(self.store.next_queued()['id'],other['id'])
        self.store.update(other['id'],state='COMPLETED')
        self.now=deferred['next_poll_at']
        out=self.run_due_passes(job,client)
        self.assertEqual(out['state'],'COMPLETED_WITH_ERRORS')
        self.assertEqual([i['error']['code'] for i in out['items']],['IMPORT_TASK_WAIT_EXPIRED']*2)
        self.assertIsNone(self.store.next_queued())
        client.pending=0;self.now+=1
        self.store.queue_verification(job['id'],[i['item_id'] for i in out['items']])
        with patch('aoxiang_upload_pipeline.original_units',return_value={}):
            out=self.run_batch(job,client)
        self.assertEqual(out['state'],'COMPLETED');self.assertEqual(client.uploads,['p0','p1'])
    def test_delayed_retry_survives_restart_with_the_original_deadline_and_receipt(self):
        job=self.batch(1);client=Platform(['p0'],pending=1)
        before=self.run_batch(job,client)
        self.assertEqual(before['items'][0]['purchase_retry']['attempt'],1)
        self.store=Workflows(self.root,clock=lambda:self.now);self.store.recover()
        self.assertEqual(self.store.get(job['id']),before)
        self.assertIsNone(self.store.next_queued())
        self.now=before['next_poll_at']
        out=self.run_batch(self.store.next_queued(),client)
        self.assertEqual(out['state'],'COMPLETED')
        self.assertEqual(client.uploads,['p0']);self.assertEqual(client.checks,{'p0':2})
    def test_pause_and_restart_keep_exact_accepted_task_without_upload_replay(self):
        job=self.batch(2);cancel=threading.Event();client=Platform(['p0','p1'],cancel=cancel)
        with self.assertRaises(Cancelled):self.run_batch(job,client,cancel=cancel)
        self.assertEqual(self.store.get(job['id'])['items'][0]['state'],'ACCEPTED')
        self.store.recover();cancel.clear();client.cancel=None
        out=self.run_batch(job,client,cancel=cancel)
        self.assertEqual(out['state'],'COMPLETED');self.assertEqual(client.uploads,['p0','p1'])
    def test_legacy_limit_keyword_is_compatible_but_no_longer_caps_uploads(self):
        job=self.batch(limit=1);client=Platform(['p0','p1','p2']);out=self.run_batch(job,client)
        self.assertEqual(client.maximum,3);self.assertIsNone(out['max_inflight'])
        self.assertEqual(out['upload_policy'],'submit_all_then_observe')
        p=self.store.prepare([head(9)]);p=self.store.update(p['id'],state='READY')
        with self.assertRaisesRegex(ValueError,'参数无效'):self.store.upload(p['id'],[0],p['sequence'],max_inflight=0)
    def test_saved_old_batch_cap_is_ignored_after_recovery(self):
        for n,limit in enumerate((1,2,4)):
            job=self.batch(7)
            self.store.update(job['id'],max_inflight=limit,upload_policy=None)
            self.store.claim(job['id']);self.store.recover()
            client=Platform(['p'+str(i) for i in range(7)],pending=999)
            out=self.run_due_passes(job,client)
            self.assertEqual(client.maximum,7);self.assertEqual(out['state'],'COMPLETED_WITH_ERRORS')
            self.assertEqual([i['error']['code'] for i in out['items']],['IMPORT_TASK_WAIT_EXPIRED']*7)
            self.store.update(job['id'],state='COMPLETED')
    def test_first_long_pending_import_does_not_stop_remaining_submissions_or_binding(self):
        job=self.batch(8);client=Platform(['p'+str(n) for n in range(8)],pending={'p0':999})
        out=self.run_due_passes(job,client)
        self.assertEqual(client.uploads,['p'+str(n) for n in range(8)])
        self.assertEqual(out['state'],'COMPLETED_WITH_ERRORS')
        self.assertEqual(out['items'][0]['error']['code'],'IMPORT_TASK_WAIT_EXPIRED')
        self.assertEqual([i['state'] for i in out['items'][1:]],['BOUND']*7)
        self.assertEqual([i['result']['binding']['orderId'] for i in out['items'][1:]],['PO-p'+str(n) for n in range(1,8)])
    def test_legacy_interrupted_running_item_reads_original_receipt_instead_of_disappearing(self):
        job=self.batch(1);self.store.update(job['id'],position=0,changes={'state':'RUNNING'})
        self.store.recover();client=Platform(['p0'])
        client.records['p0'].update(state='ACCEPTED',uploadAttempted=True,taskId='TASK-p0')
        out=self.run_batch(job,client)
        self.assertEqual(out['items'][0]['state'],'BOUND');self.assertEqual(client.uploads,[])

    def test_d16_review_retries_original_verification_without_a_submit_command(self):
        job = self.batch(2)
        error = {'code':'SUBMISSION_UNKNOWN', 'details':{'sourceId':'D16','runId':'old-run','taskId':None}}
        self.store.update(job['id'],position=0,changes={'state':'REVIEW','error':error})
        self.store.update(job['id'],position=1,changes={'state':'BOUND','result':{'binding':{'orderId':'PO-p1'}}})
        job = self.store.update(job['id'],state='COMPLETED_WITH_ERRORS')
        before = copy.deepcopy(job['items'][1])
        job = self.store.retry_items(job['id'],[0],job['sequence'])
        client = Platform(['p0','p1'])
        client.records['p0'].update(state='NEEDS_REVIEW',uploadAttempted=True,taskId='TASK-p0',error=error)
        original_request = client.request
        def verify_only(action, **values):
            self.assertNotEqual(action, 'purchase.submit')
            return original_request(action, **values)
        client.request = verify_only
        saved = self.run_batch(job,client)
        self.assertEqual(client.events,[('observe','p0')])
        self.assertEqual(saved['items'][0]['result']['binding']['orderId'],'PO-p0')
        self.assertEqual(saved['items'][0]['purchase_observation']['taskId'],'TASK-p0')
        self.assertEqual(saved['items'][1],before)
    def test_selected_dispatch_does_not_submit_or_change_unselected_orders(self):
        job=self.batch();before=self.store.get(job['id'])['items'][2]
        job=self.store.execute_selected(job['id'],[job['items'][0]['key'],job['items'][1]['key']],job['sequence'])
        client=Platform(['p0','p1','p2']);out=self.run_batch(job,client)
        self.assertEqual(out['state'],'PAUSED');self.assertEqual(client.uploads,['p0','p1']);self.assertEqual(out['items'][2],before)
    def test_removing_queued_item_during_submission_never_retargets_its_position(self):
        job=self.batch();source=self.root/'source.sqlite3'
        with closing(sqlite3.connect(source)) as db,db:
            db.execute('CREATE TABLE normal_orders(oid TEXT,day TEXT,store TEXT)')
            db.executemany('INSERT INTO normal_orders VALUES(?,?,?)',[(str(n),head(n)['day'],str(n)) for n in range(3)])
        self.store.business_path=source;store=self.store
        class RemovingPlatform(Platform):
            def request(platform,action,**values):
                r=super().request(action,**values)
                if action=='purchase.submit' and values['purchase_id']=='p0':
                    with closing(sqlite3.connect(source)) as db,db:db.execute('DELETE FROM normal_orders WHERE oid=?',('1',))
                    current=store.get(job['id']);gone=current['items'][1]
                    self.assertTrue(store.forget_missing(job['id'],gone['item_id'],'1',current['execution_token'],source))
                return r
        client=RemovingPlatform(['p0','p1','p2'])
        runner=Runner(store,client,self.root,source,cancel=threading.Event(),delay=.001,verification_interval=.001)
        out=runner.run(job['id'])
        self.assertEqual(out['state'],'COMPLETED');self.assertEqual(client.uploads,['p0','p2'])
        self.assertEqual([i['head']['oid'] for i in out['items']],['0','2'])
        self.assertEqual([i['result']['binding']['orderId'] for i in out['items']],['PO-p0','PO-p2'])
        self.assertEqual(out['items'][1]['item_id'],job['items'][2]['item_id'])
    def test_rebuild_unknown_and_bound_items_stops_before_any_batch_changes(self):
        job=self.batch();self.store.update(job['id'],position=0,changes={'state':'REVIEW','error':{'code':'SUBMISSION_UNKNOWN'}})
        self.store.update(job['id'],position=1,changes={'state':'BOUND','result':{'binding':{'orderId':'PO1'}}})
        old=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS');before=self.store.list()
        for _ in range(2):
            with self.assertRaisesRegex(ValueError,'继续核对原采购'):
                self.store.rebuild_selected(old['id'],[i['key'] for i in old['items'][:2]],old['sequence'],[head(i) for i in range(3)])
        self.assertEqual(self.store.list(),before)
    def test_rebuild_does_not_retarget_same_number_to_new_oid_or_running_task(self):
        job=self.batch(1);old=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS');wrong={**head(0),'oid':'different'}
        with self.assertRaisesRegex(ValueError,'身份不符'):self.store.rebuild_selected(old['id'],[old['items'][0]['key']],old['sequence'],[wrong])
        old=self.store.update(job['id'],state='RUNNING')
        with self.assertRaisesRegex(ValueError,'安全退出'):self.store.rebuild_selected(old['id'],[old['items'][0]['key']],old['sequence'],[head(0)])
    def test_rebuild_keeps_original_terminal_receipt_and_other_schedule(self):
        job=self.batch(2);records=[{'id':'p'+str(i),'basis':head(i),'binding':{'orderId':'PO'+str(i)}} for i in range(2)]
        self.store.configure_schedules(records,5,True)
        receipt=self.store.receipt(records)
        self.store.observe_schedule('p0',{'state':'READY','terminal':True,'summary':{'status':'已完成'}})
        old=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS')
        before=self.store.schedules()
        with self.assertRaisesRegex(ValueError,'继续核对原采购'):
            self.store.rebuild_selected(old['id'],[old['items'][0]['key']],old['sequence'],[head(0),head(1)])
        self.assertEqual(self.store.schedules(),before)
        self.assertTrue(self.store.schedule('p0')['final_pending'])
        self.assertEqual(self.store.get(receipt['id']),receipt)
    def test_related_pending_prepare_is_ended_without_touching_unselected_item(self):
        job=self.batch(1);other=self.store.prepare([head(0),head(9)]);untouched=copy.deepcopy(other['items'][1])
        self.unsent_component_record(0)
        old=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS')
        new=self.store.rebuild_selected(old['id'],[old['items'][0]['key']],old['sequence'],[head(0)])
        related=self.store.get(other['id']);self.assertEqual(related['items'][1],untouched)
        self.assertEqual(related['items'][0]['rebuild_to'],new['id']);self.assertEqual(related['items'][0]['state'],'SKIPPED')
    def test_mixed_existing_successor_and_new_item_is_rejected_atomically(self):
        job=self.batch(2);old=self.store.update(job['id'],state='COMPLETED_WITH_ERRORS')
        self.unsent_component_record(0)
        self.store.rebuild_selected(old['id'],[old['items'][0]['key']],old['sequence'],[head(0),head(1)])
        before=self.store.get(old['id'])
        with self.assertRaisesRegex(ValueError,'后继'):self.store.rebuild_selected(old['id'],[i['key'] for i in old['items']],before['sequence'],[head(0),head(1)])
        self.assertEqual(self.store.get(old['id']),before)


class CurrentHeadTests(unittest.TestCase):
    def test_read_current_revision_without_retargeting_deleted_or_recycled_original(self):
        from aoxiang_rebuild import current_heads
        from warehouse_orders import child_number
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'isolated.sqlite3'
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript('CREATE TABLE normal_orders(oid TEXT,day TEXT,store TEXT,number TEXT,current INTEGER);CREATE TABLE normal_revisions(oid TEXT,revision INTEGER,digest TEXT);CREATE TABLE archive_visibility(oid TEXT,warehouse TEXT,deleted INTEGER,token INTEGER);')
                db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?)',('original','2026-11-10','S','BH-20261110-S',2))
                db.execute('INSERT INTO normal_revisions VALUES(?,?,?)',('original',2,'current-digest'))
                db.execute('INSERT INTO archive_visibility VALUES(?,?,?,?)',('original','河北仓',0,7))
            h={**head(0),'oid':'original','store':'S','number':child_number('BH-20261110-S','河北仓'),'warehouse':'河北仓'}
            actual=current_heads(path,[{'head':h}])[0]
            self.assertEqual(actual['revision'],2);self.assertEqual(actual['digest'],'current-digest');self.assertEqual(actual['visibility_token'],7)
            with closing(sqlite3.connect(path)) as db,db:db.execute('UPDATE archive_visibility SET deleted=1')
            with self.assertRaisesRegex(ValueError,'回收站'):current_heads(path,[{'head':h}])
            with closing(sqlite3.connect(path)) as db,db:db.execute("UPDATE normal_orders SET oid='new-same-number'")
            with self.assertRaisesRegex(ValueError,'已删除'):current_heads(path,[{'head':h}])


if __name__=='__main__':unittest.main()
