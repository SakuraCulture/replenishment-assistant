"""The read-only verification probe must yield to a transaction without losing its verdict."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import allocation_recovery_smoke as smoke


class ReadDuringCommit(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.w = SimpleNamespace(result={},path=Path(directory.name)/'isolated.sqlite')

    def test_busy_snapshot_defers_and_reads_the_whole_commit(self):
        with closing(sqlite3.connect(self.w.path)) as db:
            db.execute('pragma journal_mode=delete')
            db.execute('create table jst_steps(operation text,runid text)')
            db.execute('begin exclusive')
            db.execute("insert into jst_steps values('A','R1')")
            self.assertIsNone(smoke.read_during_commit(self.w))
            self.assertEqual(len(self.w.result['read_busy']),1)
            db.execute("insert into jst_steps values('B','R1')")
            db.commit()
        self.assertEqual(smoke.read_during_commit(self.w)['steps'],[['A','R1'],['B','R1']])

    def test_non_busy_failure_is_fatal(self):
        with self.assertRaises(sqlite3.OperationalError):
            smoke.read_during_commit(self.w)  # mode=ro may never create the missing database
        self.assertFalse(self.w.path.exists())
        self.assertNotIn('read_busy',self.w.result)

    def test_probe_still_fails_on_a_paused_batch(self):
        w = self.w
        w.result['allocation'] = {'plans':[]}
        w.win = SimpleNamespace(jst_generator=SimpleNamespace(note=SimpleNamespace(text=lambda:'已暂停')))
        def wait(fn, title, timeout):
            self.assertEqual((title,timeout),('原批全部落库',120))
            self.assertIsNone(fn())
            return fn()
        w.wait=wait
        with patch.object(smoke,'snapshot',side_effect=[
                sqlite3.OperationalError('database is locked'),
                dict(batches=[['B1','paused']],members=[])]) as probe:
            with self.assertRaisesRegex(AssertionError,'paused'):
                smoke.verified(w)
            self.assertEqual(probe.call_count,2)
