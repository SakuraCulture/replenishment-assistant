"""Manual calculation receipts. No real data or platform calls."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from catalog_write_lock import FileLockBusy
import manual_checkpoint as c
import storage_chunks as chunks
import work_repository as wr


class ManualReceipts(unittest.TestCase):
    def setUp(self):
        f=TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.repo=wr.Repository(Path(f.name))
        self.path=self.repo.path
        self.run=uuid4().hex
        self.jobs={'B':{'x':1},'A':{'x':2}}
        self.inputs={'normalized':list(range(513))}
        self.profile={'id':'frozen'}
        self.day=wr.today()
        self.p=dict(day=self.day,loaded={'stores':{'B':'乙','A':'甲'}},results={},
                    states={s:dict(name=s,state='排队中') for s in self.jobs})
        self.cancel=threading.Event()

    def active(self,retry=False,jobs=None):
        j=c.Journal(self.path,self.run,self.p,None,retry)
        return j.active(jobs or self.jobs,self.profile,self.cancel)

    def test_interruption_after_commit(self):
        with self.active() as j:
            j.input('B',self.inputs)
            j.result('B',{'store':'B','amount':0,'rows':[]})
            j.input('A',self.inputs)
            with self.assertRaises(FileLockBusy):c.restore(self.path,self.run)
        self.assertEqual(c.pending(self.path,self.day)[0][2:],(2,1))
        data=c.restore(self.path,self.run)['payload']
        self.assertEqual(list(data['loaded']['stores']),['B','A'])
        self.assertEqual(data['states']['B']['state'],'已完成')
        self.assertEqual(data['states']['A']['state'],'已停止')
        self.assertEqual(data['calculation_resume']['settings'],{'A':{'x':2}})
        with self.assertRaises(wr.Conflict),self.active(True):pass
        with self.active(True,{'A':{'x':2}}) as next_owner:
            self.assertEqual(next_owner.inputs['A'].read(),self.inputs)
            with self.assertRaises(wr.Conflict):j.result('A',{'store':'A','rows':[]})
            with self.assertRaises(wr.Conflict):next_owner.result('A',{'store':'B','rows':[]})
            next_owner.result('A',{'store':'A','rows':[]})
        self.assertEqual(c.pending(self.path,self.day)[0][2:],(2,2))
        self.assertEqual(set(c.restore(self.path,self.run)['payload']['results']),{'A','B'})
        self.assertIsNone(self.repo.get_job(self.day))

    def test_handoff_requires_visible_old_version_or_draft(self):
        from operating_data.handoff import _guards
        self.assertFalse(_guards(self.path.parent,{},None)[1])
        self.p.update(schema=1,model_version='drill',input_dirty=False)
        with self.active() as j:
            j.result('B',dict(store='B',rows=[],summary=dict(amount=0)))
        def check():
            counts,holds=_guards(self.path.parent,{},None)
            self.assertEqual(counts['手动计算记录'],1)
            self.assertEqual(list(holds.values()),[1])
            self.assertIn('恢复中断计算',next(iter(holds)))
        check()
        with self.active(True,{'A':self.jobs['A']}) as j:
            j.result('A',dict(store='A',rows=[],summary=dict(amount=0)))
        check()
        # A real new revision supersedes the journal, whose evidence is retained.
        recovered=c.restore(self.path,self.run)['payload']
        self.repo.save_job(self.day,recovered)
        self.assertFalse(c.pending(self.path,self.day))
        counts,holds=_guards(self.path.parent,{},None)
        self.assertFalse(holds)
        self.assertEqual((counts['草稿'],counts['手动计算记录']),(1,1))

    def test_warehouse_probe_follows_receipt_and_verifies_immutable_rows(self):
        from scheduled_snapshots import Results
        from reuse_shared_smoke import frozen_results
        by=Results({},{})
        with self.active() as j:
            for code in self.jobs:
                value=dict(store=code,task=dict(pid=1,started=3,finished=4),rows=[{'qty':5}])
                ref=j.result(code,value)
                by.refs[code]=ref
        original=by['B']
        initial=frozen_results(by)
        self.assertIsNot(original,by['B'])
        self.assertEqual(initial,frozen_results(by))
        by['B']['rows'][0]['qty']=6
        with self.assertRaises(AssertionError):
            frozen_results(by)

    def test_pending_history_does_not_mutate_dates(self):
        with self.active() as j:
            j.result('B',{'store':'B','amount':0,'rows':[]})
        self.assertEqual(c.pending(self.path)[0][2:], (2,1,self.day))
        self.assertEqual(c.restore(self.path,self.run)['day'],self.day)
        self.assertIsNone(self.repo.get_job(self.day))

    def test_result_reference_reuses_blocks_and_keeps_manual_changes(self):
        from unittest.mock import patch
        from dataclasses import replace
        from scheduled_snapshots import subset
        from storage_chunks import prepare,put,load,known
        from contextlib import closing
        source={'store':'B','rows':[{'n':i,'sku':str(i).zfill(10)} for i in range(615)]}
        with self.active() as journal:
            ref=journal.result('B',source)
        ready=c.Completed(ref,dict(row_warehouses=['河北仓']),{})
        results=ready.attach({'A':{'store':'A','rows':[]}},'B')
        with self.assertRaises(wr.Conflict):ready.attach(results,'B')
        with self.assertRaises(wr.Conflict):ready.attach({},'A')
        payload={'results':results}
        with closing(self.repo.connect()) as db,db:
            first=known(db)
            with patch.object(c.Reference,'read',side_effect=AssertionError('不能整店展开')):
                copied=prepare(payload,first,receipt_db=self.path)
            expected=prepare({'results':{'A':results['A'],'B':source}})
            self.assertEqual(copied.digest,expected.digest)
            self.assertEqual(load(put(db,copied),db)['results']['B'],source)
            self.assertEqual(first-known(db),set())
        self.assertEqual(results['B'],source)
        alt=subset(results,['B'])
        alt['B']=dict(source,adjusted=2)
        self.assertEqual(prepare(alt,receipt_db=self.path).digest,prepare({'B':alt['B']}).digest)
        self.assertNotIn('adjusted',results['B'])
        with self.assertRaises(wr.Conflict):prepare(payload,receipt_db=self.path.parent/'other.sqlite3')
        results.refs['B']=replace(ref,digest='f'*64)
        with self.assertRaises(wr.Conflict):prepare(payload,receipt_db=self.path)
        results.refs['B']=ref
        with closing(self.repo.connect()) as db,db:
            db.execute('DELETE FROM snapshot_chunks')
        with self.assertRaisesRegex(ValueError,'快照内容块缺失'):prepare(payload,receipt_db=self.path)

    def test_manual_view_only_after_the_original_blocks_commit(self):
        from dataclasses import replace
        import pickle
        import prep_payload as pp
        from scheduled_snapshots import projection
        original = dict(store='B', rows=[], summary={'amount': 4.5}, budget={}, task={'pid': 77},
                        detail=['kept only in the original blocks'] * 4200)
        with self.active() as j:
            j.compact = True
            receipt = j.input('B', self.inputs)
            pin = pp.Pinned(j.path, j.run, 'B', receipt.digest, 513, {})
            with patch.object(pp.Pinned, 'load', return_value={}), \
                    patch('batch_service.calculate_store', return_value=original):
                full = pp.calculate({'_pinned_input': pin}, 'B', {}, {})
                small = pp.calculate({'_pinned_input': pin, '_manual_focus': None}, 'B', {}, {})
                scheduled = pp.calculate({'_pinned_input': replace(pin, manual=None)}, 'B', {}, {})
            self.assertEqual(full.value, original)
            self.assertEqual(scheduled.value, original)
            self.assertEqual(small.packed, full.packed)
            self.assertIsInstance(small.value, pp.ManualView)
            self.assertLess(len(pickle.dumps(small)), len(pickle.dumps(full)))
            small = pickle.loads(pickle.dumps(small))
            with self.assertRaises(wr.Conflict):
                small.checked('A', pin.identity)
            with self.assertRaises(wr.Conflict):
                small.checked('B', replace(pin, run='foreign').identity)
            with self.assertRaises(wr.Conflict):
                replace(small, value=replace(small.value, digest='wrong')).checked('B', pin.identity)
            for bad in [small.value, replace(small.value, task={'pid': 99}),
                        replace(small.value, head={'summary': {'amount': 500}})]:
                if bad is not small.value:
                    j.encoded['B'] = small.packed
                with self.assertRaises(wr.Conflict):
                    j.result('B', bad)
                self.assertTrue(j.valid('B'))
            with self.assertRaises(wr.Conflict):
                small.value.check('B', receipt, small.packed, {'unverified': True})
            j.encoded['B'] = small.checked('B', pin.identity)
            ref = j.result('B', small.value)
            with self.assertRaises(wr.Conflict):
                c.Completed.project(replace(ref, run='other'), small.value, None)
            view = c.Completed.project(ref, small.value, None)
            self.assertEqual(view.head, projection(original, None))
            self.assertEqual(view.task, original['task'])
            self.assertEqual(ref.read(), original)
            self.assertEqual(view.attach({}, 'B')['B'], original)
            with self.assertRaises(wr.Conflict):
                j.result('B', small.value)

    def test_before_commit(self):
        with self.active() as j:
            with patch.object(chunks,'put',side_effect=OSError('blocked write')):
                with self.assertRaises(OSError):j.result('A',{'store':'A','rows':[]})
            self.assertTrue(j.valid('A'))
        self.assertFalse(c.restore(self.path,self.run)['payload']['results'])
        with self.assertRaises(wr.Conflict),self.active(True,{'A':{'x':77}}):pass

    def test_identity_and_duplicate(self):
        with self.active() as j:
            ref=j.input('A',self.inputs)
            self.assertEqual(j.input('A',self.inputs),ref)
            with self.assertRaises(wr.Conflict):j.input('A',{'normalized':[]})
            self.assertEqual(list(c.read_rows(ref,('normalized',),513)),self.inputs['normalized'])
            with self.assertRaises(wr.Conflict):list(c.read_rows(ref,('normalized',),514))
            with closing(self.repo.connect()) as db,db:
                db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",(self.day,'new','','','',''))
            with self.assertRaises(wr.Conflict):j.result('A',{'store':'A','rows':[]})
        with self.assertRaises(wr.Conflict):c.restore(self.path,self.run)
        self.assertEqual(c.pending(self.path,self.day),[])

    def test_two_windows_cannot_confirm_same_calculation(self):
        with self.active():
            with self.assertRaises(FileLockBusy), self.active(True):pass
        with self.active(True) as j:
            j.result('B',{'store':'B','rows':[]})
            with self.assertRaises(wr.Conflict):j.result('B',{'store':'B','rows':[]})
        with closing(self.repo.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM manual_values WHERE name='result:B'").fetchone(),(1,))
