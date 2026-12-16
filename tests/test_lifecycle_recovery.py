"""Recovery must resolve commits, not roll business facts backwards or guess."""
import copy
import gzip
import hashlib
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from unittest.mock import patch
from pathlib import Path
import test_lifecycle as fixture
import lifecycle_recovery as recovery
import order_lifecycle as lc
import work_repository as wr
from runtime_support import Cancelled


class Recovery(unittest.TestCase):
    def setUp(self):
        self.f=fixture.LifecycleTests();self.f.setUp();self.path=self.f.path
        self.backup=patch('storage_chunks.backup_before_write');self.backup.start()
    def tearDown(self):self.backup.stop();self.f.tearDown()
    def task(self):return recovery.recent(self.path)[0]
    def doc(self,stage='return'):
        with closing(sqlite3.connect(self.path)) as db:return lc.current(db,self.f.h,stage)
    def interrupted(self,plan):
        with patch.object(lc,'_commit',side_effect=OSError('synthetic before business commit')):
            with self.assertRaisesRegex(OSError,'before business'):lc.commit(self.path,plan)
        return self.task()
    def test_reopen_retry_original_return_once(self):
        p=self.f.plan();task=self.interrupted(p)
        self.assertIsNone(self.doc());self.assertEqual(recovery.inspect(self.path,task['id'])['action'],'retry')
        r=recovery.recover(self.path,task['id']);self.assertEqual(r['action'],'completed')
        self.assertEqual(self.doc()['version'],1);self.assertEqual(self.doc()['digest'],p['plans'][0]['digest'])
        again=recovery.recover(self.path,task['id']);self.assertEqual(again['receipt'],r['receipt']);self.assertEqual(self.doc()['version'],1)
    def test_saved_receipt_failure_is_recovered_from_actual_database(self):
        p=self.f.plan()
        with patch.object(recovery,'_publish',side_effect=OSError('receipt disk unavailable')):result=lc.commit(self.path,p)
        task=self.task();self.assertEqual(task['state'],'prepared')
        with patch.object(lc,'_commit',side_effect=AssertionError('must not re-save')):
            r=recovery.recover(self.path,task['id'])
        self.assertEqual(r['receipt'],result);self.assertEqual(self.doc()['version'],1)
    def test_exception_after_actual_commit_does_not_replay(self):
        p=self.f.plan();commit=lc._commit
        def committed(*a,**kw):commit(*a,**kw);raise RuntimeError('lost reply after COMMIT')
        with patch.object(lc,'_commit',committed),self.assertRaisesRegex(RuntimeError,'lost reply'):lc.commit(self.path,p)
        task=self.task();self.assertEqual(task['error']['message'],'lost reply after COMMIT')
        self.assertIn('RuntimeError',task['error']['traceback'])
        self.assertEqual(recovery.recover(self.path,task['id'])['action'],'completed');self.assertEqual(self.doc()['version'],1)
    def test_recovery_preserves_newer_fact(self):
        p=self.f.plan();task=self.interrupted(p)
        self.f.save('return',[{'门店确认数量':27}])
        before=self.doc()
        with self.assertRaises(wr.Conflict):recovery.recover(self.path,task['id'])
        self.assertEqual(self.doc(),before)
    def test_upstream_change_does_not_bypass_original_validator(self):
        self.f.save('return');p=self.f.plan(self.f.scan('payment'));task=self.interrupted(p)
        self.f.save('return',[{'门店确认数量':31}])
        with self.assertRaisesRegex(wr.Conflict,'上游'):recovery.recover(self.path,task['id'])
        self.assertIsNone(self.doc('payment'))
    def test_missing_or_modified_original_file_is_not_trusted(self):
        for changed in (False,True):
            with self.subTest(changed=changed):
                p=self.f.plan();task=self.interrupted(p);f=Path(p['files'][0]['path'])
                if changed:f.write_bytes(b'not the frozen source')
                else:f.unlink()
                with self.assertRaises((ValueError,FileNotFoundError)):recovery.recover(self.path,task['id'])
                self.assertIsNone(self.doc())
    def test_checkpoint_digest_failure_cannot_save(self):
        task=self.interrupted(self.f.plan());file=recovery.directory(self.path)/(task['id']+'.json.gz')
        raw=gzip.decompress(file.read_bytes()).replace(b'"changed": true',b'"changed":false')
        self.assertNotEqual(hashlib.sha256(raw).hexdigest(),task['preview_sha256']);file.write_bytes(gzip.compress(raw))
        with self.assertRaisesRegex(ValueError,'摘要'):recovery.recover(self.path,task['id'])
        self.assertIsNone(self.doc())
    def test_cancel_before_save_has_no_checkpoint_or_business_mutation(self):
        p=self.f.plan();stop=threading.Event();stop.set()
        with self.assertRaises(Cancelled):lc.commit(self.path,p,cancel=stop)
        self.assertEqual(recovery.recent(self.path),[]);self.assertIsNone(self.doc())
    def test_recovery_can_be_cancelled_then_retried(self):
        task=self.interrupted(self.f.plan());stop=threading.Event();stop.set()
        with self.assertRaises(Cancelled):recovery.recover(self.path,task['id'],cancel=stop)
        self.assertIsNone(self.doc());self.assertEqual(recovery.recover(self.path,task['id'])['action'],'completed')
    def test_failed_recovery_retains_original_preview_for_next_attempt(self):
        task=self.interrupted(self.f.plan())
        with patch.object(lc,'_commit',side_effect=OSError('recovery attempt failed')),self.assertRaises(OSError):recovery.recover(self.path,task['id'])
        self.assertEqual(self.task()['id'],task['id']);self.assertTrue((recovery.directory(self.path)/(task['id']+'.json.gz')).exists())
        recovery.recover(self.path,task['id']);self.assertEqual(self.doc()['version'],1)
    def test_complete_return_operations_payment_receipt_share_same_recovery(self):
        for stage in ('return','operations','payment','receipt'):
            with self.subTest(stage=stage):
                if stage=='operations':
                    import operations_flow
                    plan=operations_flow.adopt_plan(self.path,[self.f.h])
                else:plan=self.f.plan(self.f.scan(stage))
                task=self.interrupted(plan);recovery.recover(self.path,task['id'])
                self.assertEqual(self.doc(stage)['digest'],plan['plans'][0]['digest'])
                self.assertEqual(self.doc(stage)['version'],1)
                self.assertFalse((recovery.directory(self.path)/(task['id']+'.json.gz')).exists())
    def test_stale_preview_recovery_does_not_mutate_other_warehouse(self):
        task=self.interrupted(self.f.plan());other=self.f.heads[1]
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(lc.current(db,other,'return'))
        recovery.recover(self.path,task['id'])
        with closing(sqlite3.connect(self.path)) as db:self.assertIsNone(lc.current(db,other,'return'))
    def test_read_only_recovery_never_turns_into_new_save(self):
        task = self.interrupted(self.f.plan())
        reviewed = recovery.inspect(self.path, task['id'])
        reviewed['action'] = 'completed'
        with self.assertRaises(wr.Conflict):
            recovery.recover(self.path, task['id'], reviewed=reviewed)
        self.assertIsNone(self.doc())

    def test_reviewed_recovery_pins_exact_rows_and_original_preview(self):
        task = self.interrupted(self.f.plan())
        reviewed = recovery.inspect(self.path, task['id'])
        for key, new in [('id', '1'*32), ('preview_sha256','0'*64), ('entries',[])]:
            changed = copy.deepcopy(reviewed)
            changed['checkpoint'][key] = new
            with self.subTest(key=key), self.assertRaises(wr.Conflict):
                recovery.recover(self.path, task['id'], reviewed=changed)
            self.assertIsNone(self.doc())
        receipt = recovery.recover(self.path, task['id'], reviewed=reviewed)
        self.assertEqual(self.doc()['version'], 1)
        again = recovery.recover(self.path, task['id'], reviewed=reviewed)
        self.assertEqual(receipt['receipt'], again['receipt'])
        self.assertEqual(self.doc()['version'], 1)

    def test_recovery_refuses_a_mismatched_checkpoint_before_saving(self):
        task = self.interrupted(self.f.plan())
        file = recovery.directory(self.path)/(task['id']+'.json')
        draft = wr.loads(file.read_text('utf-8'))
        draft['entries'][0]['digest'] = '0'*64
        file.write_text(wr.dumps(draft), encoding='utf8')
        reviewed = recovery.inspect(self.path,task['id'])
        self.assertEqual(reviewed['action'], 'retry')
        with self.assertRaises(wr.Conflict):
            recovery.recover(self.path,task['id'],reviewed=reviewed)
        self.assertIsNone(self.doc())

    def test_recovery_stage_and_order_must_match_on_the_same_entry(self):
        task = self.interrupted(self.f.plan())
        first = task['entries'][0]['head']
        extra = copy.deepcopy(task['entries'][0])
        extra['stage'] = 'payment'
        extra['head']['warehouse'] = '另一仓'
        task['entries'].append(extra)
        with patch.object(recovery,'_read',return_value=task):
            self.assertFalse(recovery.recent(self.path,[first],'payment'))
            self.assertEqual(recovery.recent(self.path,[first],'return'),[task])

    def test_scope_search_never_changes_atomic_batch_scope(self):
        from lifecycle_batch import prepare
        scans=[]
        for h in self.f.heads:
            old=self.f.h;self.f.h=h
            try:scans.append({'scan':self.f.scan(items=[{'供货仓':h['warehouse'],'商品编码':'0001' if h['warehouse']=='河北仓' else '0002'}]),'target':h,'selected':True})
            finally:self.f.h=old
        plan=prepare(self.path,scans);task=self.interrupted(plan)
        found=recovery.recent(self.path,[self.f.h]);self.assertEqual(found[0]['id'],task['id']);self.assertEqual(len(found[0]['entries']),2)
        recovery.recover(self.path,task['id'])
        with closing(sqlite3.connect(self.path)) as db:self.assertEqual(db.execute('SELECT count(*) FROM lifecycle_versions').fetchone()[0],2)
    def test_deletion_removes_draft_and_late_reply_cannot_recreate(self):
        p=self.f.plan();task=self.interrupted(p)
        import data_maintenance as maintenance
        plan=maintenance.prepare(self.path,[self.f.h]);maintenance.execute(self.path,plan,True)
        self.assertEqual(recovery.recent(self.path),[])
        self.assertFalse(recovery._publish(self.path,task))
        self.assertFalse((recovery.directory(self.path)/(task['id']+'.json.gz')).exists())
    def test_identifiers_are_validated_before_access(self):
        for value in ('../workbench.sqlite3','x','A'*32):
            with self.subTest(value=value),self.assertRaises(ValueError):recovery.inspect(self.path,value)
    def test_bad_checkpoint_does_not_hide_other_recoverable_operations(self):
        task=self.interrupted(self.f.plan());root=recovery.directory(self.path)
        (root/('f'*32+'.json')).write_text('corrupted','utf-8')
        records=recovery.recent(self.path)
        self.assertEqual({r['id'] for r in records},{task['id'],'f'*32})
        self.assertEqual(next(r for r in records if r['id']=='f'*32)['state'],'unreadable')
        self.assertEqual(recovery.recover(self.path,task['id'])['action'],'completed')

    def test_checkpoint_publication_does_not_require_readers_to_finish(self):
        plan=self.f.plan();before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute('BEGIN');reader.execute('SELECT count(*) FROM normal_orders').fetchone()
            task=recovery.begin(self.path,plan)
            self.assertEqual(recovery.inspect(self.path,task['id'])['action'],'retry')
            self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)
        self.assertEqual(recovery.recover(self.path,task['id'])['action'],'completed')

    def test_checkpoint_receipt_publication_also_allows_active_reader(self):
        task=recovery.begin(self.path,self.f.plan());task.update(state='interrupted',error={'message':'synthetic failure'})
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute('BEGIN');reader.execute('SELECT count(*) FROM normal_orders').fetchone()
            self.assertTrue(recovery._publish(self.path,task))
            self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)
        self.assertEqual(self.task()['error']['message'],'synthetic failure')

    def test_publication_still_excludes_deletion_writer_until_files_are_durable(self):
        atomic=recovery._atomic;observed=[]
        def checked(*args):
            with closing(sqlite3.connect(self.path,timeout=.01)) as writer:
                with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):writer.execute('BEGIN IMMEDIATE')
            observed.append(True);return atomic(*args)
        with patch.object(recovery,'_atomic',checked):task=recovery.begin(self.path,self.f.plan())
        with patch.object(recovery,'_atomic',checked):self.assertTrue(recovery._publish(self.path,task))
        self.assertEqual(len(observed),2)
        with closing(sqlite3.connect(self.path,timeout=.01)) as writer:
            writer.execute('BEGIN IMMEDIATE');writer.rollback()
        self.assertIsNone(self.doc())

    def test_failed_publication_releases_only_technical_lock(self):
        with patch.object(recovery,'_atomic',side_effect=OSError('synthetic publication error')):
            with self.assertRaisesRegex(OSError,'publication error'):recovery.begin(self.path,self.f.plan())
        with closing(sqlite3.connect(self.path,timeout=.01)) as writer:
            writer.execute('BEGIN IMMEDIATE');writer.rollback()
        self.assertIsNone(self.doc())
        task=recovery.begin(self.path,self.f.plan())
        self.assertEqual(recovery.recover(self.path,task['id'])['action'],'completed')
