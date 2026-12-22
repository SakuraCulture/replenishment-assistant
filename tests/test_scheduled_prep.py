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

    def execute(self, mode='pipeline'):
        with patch.dict(os.environ, REPLENISHMENT_PREP_MODE=mode):
            se.Runner(self.repo, self.backend, self.root).execute(self.rid)
        return self.repo.get(self.rid)

    def test_stop_read_then_resume_without_replacing_ready(self):
        original = file_intake.check_file
        reads = []
        def read(*args, **kw):
            reads.append((threading.current_thread().name, kw['store']))
            if kw['store'] == 'B':
                self.repo.request_pause(self.rid)
                kw['cancel'].set()
            return original(*args, **kw)
        with patch.object(file_intake, 'check_file', read):
            state = self.execute()
        self.assertEqual(state['state'], 'PAUSED', state['message'])
        self.assertEqual([x[1] for x in reads], ['A','B'])
        self.assertTrue(all(t.startswith('scheduled-read') for t,_ in reads))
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
        with patch.object(batch_service,'ThreadPoolExecutor', wraps=batch_service.ThreadPoolExecutor), \
                patch.object(file_intake,'check_file',wraps=file_intake.check_file) as check:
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
