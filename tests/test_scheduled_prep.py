"""Optional scheduled pipeline: use real stores, real process pool and isolated databases."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from test_scheduled_replenishment import fixture, LocalBackend, sr, se, batch_service
import file_intake
import prep_timing


class FrozenSourceErrors(unittest.TestCase):
    def test_preserve_partition_error_while_requiring_reference(self):
        from scheduled_reads import Request, read_sales
        args=('01.xlsx','a',frozenset({'01'}),'{"mode":"active"}')
        request=Request('01','.',(args,))
        with patch('operating_data.readers.checked') as checked:
            checked.return_value={'report':{'error':'分区数据损坏，请恢复原版'}}
            with self.assertRaisesRegex(ValueError, '01.*分区数据损坏'):
                read_sales(request)
            checked.return_value={'report':{'error':''}}
            with self.assertRaisesRegex(ValueError, '01.*原经营版本核对失败'):
                read_sales(request)


class ScheduledPrepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        work, self.plan, _, self.catalogs, self.manifest = fixture(self.root)
        for f in self.manifest['files']:
            f.update(rows=2, columns=11)
        self.repo = sr.Repository(work.path)
        self.backend = LocalBackend(self.catalogs, self.manifest)
        self.backend.commit_sample = lambda: dict(commit_limit_bytes=8<<30,
            commit_total_bytes=1<<30, physical_available_bytes=6<<30)
        self.rid = self.repo.manual(self.plan)['id']

    def execute(self, mode='dual'):
        from prep_policy import read,save
        if mode=='original':
            save(self.repo.path,read(self.repo.path),True,False,'QA')
        with patch.dict(os.environ):
            os.environ.pop('REPLENISHMENT_PREP_MODE',None)
            se.Runner(self.repo, self.backend, self.root).execute(self.rid)
        return self.repo.get(self.rid)

    def test_stop_read_then_resume_without_replacing_ready(self):
        from test_prep_policy import adopt
        adopt(self.root,self.manifest,self.repo.get(self.rid)['day'])
        original = prep_timing.Trace.event
        reads = []
        def event(trace, store, stage, **kw):
            original(trace,store,stage,**kw)
            if stage=='prepare_start':
                reads.append(store)
            if stage=='read_start':
                self.assertNotEqual(os.getpid(),kw['pid'])
            if store=='A' and stage=='submitted':
                self.repo.request_pause(self.rid)
        with patch.object(prep_timing.Trace,'event',event):
            state=self.execute()
        self.assertEqual(state['state'], 'PAUSED', state['message'])
        self.assertEqual(reads, ['A','B'])
        before = self.repo.digests(self.rid)
        self.assertIn('result:A', before)
        self.assertNotIn('input:B', before)
        self.repo.resume(self.rid, state['revision'])
        self.assertEqual(self.execute('original')['state'], 'COMPLETE')
        after = self.repo.digests(self.rid)
        for key in ('input:A', 'result:A'):
            self.assertEqual(before[key], after[key])

    def test_missing_counters_falls_back(self):
        self.backend.commit_sample = lambda: {}
        with patch.object(file_intake,'check_file',wraps=file_intake.check_file) as check:
            result = self.execute()
        self.assertEqual(result['state'],'COMPLETE',result['message'])
        self.assertEqual(check.call_count, 2)
        self.assertFalse(any(c.kwargs.get('scheduled_scalars') for c in check.call_args_list))

    def test_exact_fingerprint(self):
        for a,b in [(0,False), (0,0.), (0.,-0.), ('01',1), (1,True), ([],[])]:
            self.assertFalse(batch_service._same_cells({'k':a},{'k':b}))
        self.assertTrue(batch_service._same_cells(dict(k='001',s=None),dict(s=None,k='001')))

    def test_trace_private(self):
        data = prep_timing.clean(dict(attempt='123456abcdef',seq=1,stage='saved',name='never',
                                      code='private',path='private'))
        self.assertNotIn('private',repr(data))
        self.assertNotIn('name',data)
        self.assertIsNone(prep_timing.clean(dict(attempt='bad',stage='saved')))


    def test_collection_retry_only_when_busy(self):
        from timed_workbench_ui import read_collections
        from sqlite3 import OperationalError
        from unittest.mock import Mock
        cancel=threading.Event()
        locked=OperationalError('database is locked')
        read=Mock(side_effect=[locked, '40/40'])
        self.assertEqual(read_collections(read,(),cancel),'40/40')
        self.assertEqual(read.call_count,2)
        read=Mock(side_effect=OperationalError('disk I/O error'))
        with self.assertRaises(OperationalError):
            read_collections(read,(),cancel)
        self.assertEqual(read.call_count,1)
        read=Mock(side_effect=locked)
        with patch.object(cancel,'wait'), self.assertRaises(OperationalError):
            read_collections(read,(),cancel)
        self.assertEqual(read.call_count,6)

    def test_input_blocks_equal_and_digest_still_mandatory(self):
        self.assertEqual(self.execute()['state'],'COMPLETE')
        key='input:A'
        expected=self.repo.digests(self.rid)[key]
        self.assertEqual(self.repo.value(self.rid,key,expected=expected),
                         self.repo.value(self.rid,key,expected=expected,bounded=True))
        with self.assertRaises(se.wr.Conflict):
            self.repo.value(self.rid,key,expected='0'*64,bounded=True)
