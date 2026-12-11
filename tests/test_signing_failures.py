"""Signing failure evidence, atomicity, and fixed-revision export recovery."""
import copy
import gc
import json
import tempfile
import unittest
import weakref
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import normal_delivery as delivery
import normal_orders
import work_repository as wr
import export_receipts
import export_recovery
from work_failures import FailureContext, WorkFailure
from test_preissue import result, row
from version_info import MODEL_VERSION


class SigningFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = wr.Repository(self.root / 'settings')
        self.repo = normal_orders.Repository(self.work)
        self.output = self.root / 'output'; self.output.mkdir()

    def tearDown(self): self.tmp.cleanup()

    def payload(self, count=1):
        results = {}
        for n in range(count):
            store = 'S' + str(n + 1)
            value = copy.deepcopy(result([row('a'), row('b')]))
            value['store'] = store; value['store_name'] = '合成店' + store
            for d in value['rows']: d['B'] = store
            value['rows'][1]['AU'] = '山东仓'
            results[store] = value
        return dict(schema=1, day=wr.today(), model_version=MODEL_VERSION, input_dirty=False,
                    results=results, states={s:dict(state='已完成', name=r['store_name']) for s,r in results.items()})

    def prepare(self, count=1):
        payload = self.payload(count)
        return delivery.prepare_batch(self.repo, payload, list(payload['results']))

    def task(self): return export_receipts.recent(self.work.path)[0]

    def interrupt_mixed_signing(self, after_commit):
        payload = self.payload(2)
        self.repo.confirm(payload, ['S1'], None, {'S1': None}, warehouses={'S1': ['河北仓']})
        batch = delivery.prepare_batch(self.repo, payload, ['S1', 'S2'])
        self.assertEqual(sum(len(plan['files']) for plan in batch['plans']), 4)
        confirm = self.repo.confirm

        class Interrupted(BaseException):
            pass

        def interrupt(*args, **options):
            remember = options['prepared_heads']

            def remember_then_stop(heads):
                remember(heads)
                if not after_commit:
                    raise Interrupted()

            options['prepared_heads'] = remember_then_stop
            confirm(*args, **options)
            raise Interrupted()

        with patch.object(self.repo, 'confirm', side_effect=interrupt), self.assertRaises(Interrupted):
            delivery.execute_batch(self.repo, batch, self.output)
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(len(self.task()['files']), 4)
        return {head['store']: head for head in self.repo.headers()}

    def test_mixed_signing_before_commit_keeps_all_candidates_but_blocks_unissued(self):
        self.assertEqual(set(self.interrupt_mixed_signing(False)), {'S1'})
        review = export_recovery.inspect(self.work.path, self.task()['id'])
        self.assertEqual([row['action'] for row in review['items']].count('blocked'), 3)
        self.assertEqual([row['action'] for row in review['items']].count('export'), 1)
        blocked = next(row['index'] for row in review['items'] if row['action'] == 'blocked')
        with self.assertRaisesRegex(ValueError, '原修订待核'):
            export_recovery.recover(self.work.path, review, [blocked], self.output)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_mixed_signing_after_commit_recovers_initial_files_by_original_revision(self):
        heads = self.interrupt_mixed_signing(True)
        self.assertEqual({store: head['revision'] for store, head in heads.items()}, {'S1': 1, 'S2': 1})
        review = export_recovery.inspect(self.work.path, self.task()['id'])
        self.assertEqual([row['action'] for row in review['items']], ['export'] * 4)
        recovered = export_recovery.recover(self.work.path, review, [0, 1, 2, 3], self.output)
        self.assertEqual(len(recovered['paths']), 4)
        self.assertEqual({head['store']: head for head in self.repo.headers()}, heads)

    def test_mixed_signing_receipt_still_prunes_the_exact_deleted_warehouse(self):
        import data_maintenance
        self.interrupt_mixed_signing(True)
        stale = self.task()
        target = next(item['head'] for item in stale['files']
                      if (item['store'], item['warehouse']) == ('S1', '河北仓'))
        deletion = data_maintenance.prepare(self.work.path, [target])
        data_maintenance.execute(self.work.path, deletion, True)
        self.assertTrue(export_receipts.update(self.work.path, stale))
        self.assertEqual({(item['store'], item['warehouse']) for item in self.task()['files']},
                         {('S1', '山东仓'), ('S2', '河北仓'), ('S2', '山东仓')})

    def test_owned_input_is_released_only_after_commit_and_exact_recovery_heads(self):
        batch=self.prepare(2);before=copy.deepcopy(batch['payload']);original=delivery._write_exports;commits=[]
        def progress(value):
            if getattr(value,'active',None) is True:
                self.assertEqual(batch['payload'],before);commits.append(True)
        def write(repo,records,receipt,*args):
            self.assertTrue(commits);self.assertEqual(len(repo.headers()),2)
            self.assertEqual(batch['payload'],{});self.assertTrue(batch['consumed'])
            self.assertTrue(all(item['head'] for item in receipt['files']))
            stored=self.work.get_job(before['day'])['payload']
            self.assertEqual(stored,before)
            return original(repo,records,receipt,*args)
        with patch.object(delivery,'_write_exports',side_effect=write):
            result=delivery.execute_batch(self.repo,batch,self.output,progress=progress,consume=True)
        self.assertEqual(len(result['paths']),4)
        with self.assertRaisesRegex(ValueError,'不能重放旧确认'):delivery.execute_batch(self.repo,batch,self.output,consume=True)

    def test_failed_commit_does_not_consume_owned_input(self):
        batch=self.prepare();before=copy.deepcopy(batch['payload'])
        with patch.object(self.repo,'confirm',side_effect=MemoryError('synthetic precommit')):
            with self.assertRaises(WorkFailure):delivery.execute_batch(self.repo,batch,self.output,consume=True)
        self.assertEqual(batch['payload'],before);self.assertFalse(batch.get('consumed',False));self.assertFalse(self.repo.headers())

    def test_failed_file_after_owned_release_keeps_signed_data_and_original_recovery(self):
        batch=self.prepare();before=copy.deepcopy(batch['payload'])
        with patch.object(delivery.normal_exports,'export',side_effect=OSError('synthetic file failure')):
            with self.assertRaises(WorkFailure):delivery.execute_batch(self.repo,batch,self.output,consume=True)
        self.assertEqual(batch['payload'],{});self.assertTrue(self.repo.headers())
        self.assertEqual(self.work.get_job(before['day'])['payload'],before)
        review=export_recovery.inspect(self.work.path,self.task()['id'])
        self.assertTrue(all(r['action']=='export' for r in review['items']))

    def test_default_delivery_keeps_borrowed_input(self):
        batch=self.prepare();before=copy.deepcopy(batch['payload'])
        delivery.execute_batch(self.repo,batch,self.output)
        self.assertEqual(batch['payload'],before);self.assertFalse(batch.get('consumed',False))

    def test_empty_memory_error_has_type_stack_stage_and_no_false_commit(self):
        batch = self.prepare()
        with patch.object(self.repo, 'confirm', side_effect=MemoryError()):
            with self.assertRaises(WorkFailure) as caught:
                delivery.execute_batch(self.repo, batch, self.output)
        task = self.task(); evidence = task['failure']
        self.assertEqual(evidence['exception_type'], 'MemoryError')
        self.assertEqual(evidence['commit_state'], 'not_started')
        self.assertIn('MemoryError', str(caught.exception))
        self.assertLess(str(caught.exception).index('原因：'), str(caught.exception).index('未生成：'))
        saved = json.loads(Path(evidence['diagnostic']).read_text('utf-8'))
        self.assertIn('MemoryError', saved['traceback']); self.assertEqual(saved['operation'], 'delivery_execute')
        self.assertEqual(self.repo.headers(), []); self.assertEqual(list(self.output.iterdir()), [])

    def test_empty_assertion_and_failed_diagnostic_write_retain_first_error(self):
        context = FailureContext('confirm_normal')
        context.progress('校验所选门店')
        try: raise AssertionError()
        except AssertionError as exc:
            with patch('work_failures.tempfile.mkstemp', side_effect=PermissionError('diagnostic denied')):
                evidence = context.capture(exc, self.work.path)
        self.assertEqual(evidence['exception_type'], 'AssertionError')
        self.assertIn('AssertionError', evidence['reason'])
        self.assertIn('diagnostic denied', evidence['diagnostic_error'])
        self.assertIn('raise AssertionError()', evidence['traceback'])

    def test_commit_exception_is_unknown_not_falsely_successful(self):
        from runtime_support import CommitProgress
        context = FailureContext('confirm_normal'); context.progress(CommitProgress(True))
        evidence = context.capture(OSError('commit failed'), self.work.path)
        self.assertEqual(evidence['commit_state'], 'unknown')

    def test_precommit_transaction_failure_has_exact_heads_but_cannot_recover(self):
        batch = self.prepare(2)
        with closing(self.work.connect()) as db, db:
            db.execute("CREATE TRIGGER qa_abort BEFORE INSERT ON normal_revisions WHEN NEW.oid != (SELECT oid FROM normal_orders ORDER BY rowid LIMIT 1) BEGIN SELECT RAISE(ABORT,'isolated second-store failure'); END")
        with self.assertRaises(WorkFailure) as caught:
            delivery.execute_batch(self.repo, batch, self.output)
        task = self.task()
        self.assertIn('isolated second-store failure', str(caught.exception))
        self.assertTrue(all(f['head'] for f in task['files']))
        self.assertEqual(self.repo.headers(), []); self.assertIsNone(self.work.get_job(wr.today()))
        review = export_recovery.inspect(self.work.path, task['id'])
        self.assertTrue(all(r['action']=='blocked' for r in review['items']))

    def test_postcommit_empty_error_recovers_exact_original_without_resigning(self):
        batch = self.prepare(2)
        with patch.object(self.repo, 'verify_issued', side_effect=MemoryError()):
            with self.assertRaises(WorkFailure): delivery.execute_batch(self.repo, batch, self.output)
        task = self.task(); heads = self.repo.headers()
        self.assertEqual(len(heads), 2)
        self.assertEqual(task['failure']['commit_state'], 'committed')
        self.assertEqual(list(self.output.iterdir()), [])
        review = export_recovery.inspect(self.work.path, task['id'])
        self.assertTrue(all(r['action']=='export' for r in review['items']))
        recovered = export_recovery.recover(self.work.path, review, list(range(4)), self.output)
        self.assertEqual(len(recovered['paths']), 4); self.assertEqual(self.repo.headers(), heads)
        self.assertTrue(all(h['revision']==1 for h in heads))

    def test_first_sign_reads_only_one_store_at_a_time_and_tracking_finds_all(self):
        batch = self.prepare(3)
        import warehouse_execution
        read = self.repo.get; read_child = warehouse_execution.get_order; references = []; calls = []
        class Tracked(dict): pass
        def get(repository,head,*args, **kwargs):
            gc.collect()
            self.assertTrue(all(ref() is None for ref in references))
            value = Tracked(read_child(repository,head,*args, **kwargs)); references.append(weakref.ref(value)); calls.append((head['store'],head['warehouse']))
            return value
        # Warehouse snapshots are now authority: retaining only a parent get()
        # call count would miss decoded child trees accumulating between files.
        with patch('warehouse_execution.get_order', side_effect=get):
            receipt = delivery.execute_batch(self.repo, batch, self.output)
        self.assertEqual(calls, [(s,w) for s in ('S1','S2','S3') for w in ('河北仓','山东仓')])
        self.assertEqual(len(receipt['paths']), 6); self.assertEqual(len(receipt['orders']), 3)
        self.assertTrue(all('payload' not in h for h in receipt['orders']))
        for store, value in batch['payload']['results'].items():
            self.assertEqual(read(wr.today(), store)['payload']['result'], value)
        import daily_batch
        records = daily_batch.read(self.work.path, self.root/'tracking.sqlite3', {'from':wr.today(), 'to':wr.today(), 'all_matched':True})
        self.assertEqual(records['count'], 6)
        self.assertEqual({h['store'] for h in records['records']}, {'S1','S2','S3'})

    def test_callback_failure_stops_before_any_signature_write(self):
        payload = self.payload()
        with self.assertRaisesRegex(OSError, 'cannot retain exact identities'):
            self.repo.confirm(payload, ['S1'], None, {'S1':None},
                              prepared_heads=lambda _: (_ for _ in ()).throw(OSError('cannot retain exact identities')))
        self.assertEqual(self.repo.headers(), [])

    def test_receipt_database_lock_does_not_replace_original_failure(self):
        import sqlite3
        batch = self.prepare()
        save = export_receipts.save
        def fail_updates(database, receipt):
            if receipt.get('failure'): raise sqlite3.OperationalError('isolated receipt lock')
            return save(database, receipt)
        with patch.object(self.repo, 'confirm', side_effect=MemoryError()), patch.object(export_receipts, 'save', side_effect=fail_updates):
            with self.assertRaises(WorkFailure) as caught:
                delivery.execute_batch(self.repo, batch, self.output)
        self.assertEqual(caught.exception.evidence['exception_type'], 'MemoryError')
        self.assertIn('isolated receipt lock', str(caught.exception))
        self.assertTrue(Path(caught.exception.evidence['diagnostic']).is_file())

    def test_worker_preserves_original_type_and_traceback(self):
        from ui_work_io import Session
        with Session(self.work.path) as session:
            with self.assertRaises(WorkFailure) as caught:
                session.call('confirm_normal', None, lambda _:None)
        evidence = caught.exception.evidence
        self.assertEqual(evidence['exception_type'], 'ValueError')
        self.assertEqual(evidence['operation'], 'confirm_normal')
        self.assertIn('缺少已核对的正常单', evidence['reason'])
        self.assertIn('work_io_process.py', evidence['traceback'])
        self.assertTrue(Path(evidence['diagnostic']).is_file())


if __name__ == '__main__': unittest.main()
