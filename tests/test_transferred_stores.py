from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import scheduled_replenishment as sr
from scheduled_ui import Window
from work_repository import Repository


class TransferredStoreTests(TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.first=datetime(2025,12,31,23,55,tzinfo=sr.TZ)
        self.today=datetime(2026,1,1,0,5,tzinfo=sr.TZ)
        self.repo=sr.Repository(Repository(Path(root.name)).path, lambda:self.today)
        schedule=dict(name='跨年',plan_id='P',kind='once',time='23:55',date='2025-12-31',enabled=True,
                      _dispatch={'retry':True})
        self.repo.accept_workbench(schedule,'key',self.first,'year-end',self.first.isoformat())

    def prepare(self, extra=()):
        stores=[dict(code='A',state='READY'),dict(code='B',state='TRANSFERRED'),*extra]
        return self.repo.change('year-end',state='REVIEW',stores=stores,observation_steps={'2026-01-01':'next'})

    def test_manual_and_automatic_retry_cannot_reopen_transferred_only(self):
        row=self.prepare()
        self.assertFalse(self.repo.workbench_candidates())
        self.assertEqual(Window.retryable_stores(None,row),[])
        for selected in (None,['B']):
            with self.assertRaises(ValueError):
                self.repo.resume(row['id'],row['revision'],selected)
        self.assertEqual(self.repo.get(row['id']),row)

    def test_scope_persists_for_remaining_failed_store_only(self):
        row=self.prepare([dict(code='C',state='FAILED')])
        self.assertEqual(Window.retryable_stores(None,row),['C'])
        with self.assertRaises(ValueError):
            self.repo.resume(row['id'],row['revision'],['C','B'])
        resumed=self.repo.resume(row['id'],row['revision'])
        self.assertEqual(resumed['retry_codes'],['C'])
        self.assertIsNone(resumed['retry_id'])  # continue remains a continuation, not a new dispatch
        self.assertEqual(resumed['day'],'2025-12-31')

    def test_waiting_for_first_grant_is_not_a_transfer(self):
        row=self.repo.change('year-end',state='REVIEW',stores=[])
        self.assertEqual(len(self.repo.workbench_candidates()),1)
        self.assertIsNone(self.repo.resume(row['id'],row['revision'])['retry_codes'])
