"""The scheduled run must own an export before another screen can see it."""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aoxiang_jobs import Jobs
from scheduled_platforms import Platforms
from scheduled_replenishment import Repository
import work_repository as wr


class ExportHandoff(unittest.TestCase):
    def setUp(self):
        path = TemporaryDirectory()
        self.addCleanup(path.cleanup)
        root = Path(path.name)
        self.repo = Repository(wr.Repository(root).path)
        self.jobs = Jobs(root/'aoxiang/jobs.sqlite3')
        self.repo.ensure()
        with self.repo.db(True) as db:
            row = self.repo._create(db,{},'manual:test',self.repo.clock())
        self.run = self.repo.claim(row['id'])
        self.runner = SimpleNamespace(repo=self.repo,rid=row['id'],epoch=self.run['epoch'])
        self.scope = ['HB','SD']
        self.config = dict(enabled=True,configured=True,store_mapping_version='1'*64,
                           account_binding={'account_id':'test','merchant_code':'test'},
                           targets=[{'buyerWarehouseCode':c,'displayName':c} for c in self.scope])

    def register(self,original=None,scope=None):
        current = original or self.repo.get(self.runner.rid)
        return Platforms.register_export(self.runner,self.jobs,current,scope or self.scope,self.config)

    def test_roll_back_owning_transaction_does_not_leave_manual_work(self):
        with patch('sqlite_write.commit',side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                self.register()
        self.assertEqual(self.jobs.recent(),[])
        self.assertEqual(self.repo.get(self.runner.rid)['external'],{})
        job = self.register()
        self.assertEqual(self.repo.get(self.runner.rid)['external']['ax'],job['id'])
        self.assertEqual(len(self.jobs.unfinished()),1)

    def test_reopen_after_first_commit_freezes_id_and_exact_members(self):
        with patch.object(self.jobs,'register',side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.register()
        row = self.repo.get(self.runner.rid)
        cid = row['external']['ax']
        self.assertEqual(self.jobs.recent(),[])
        with self.assertRaisesRegex(ValueError,'门店范围'):
            self.register(scope=['SD','HB'])
        self.config['store_mapping_version']='2'*64
        job = self.register()
        self.assertEqual(job['id'],cid)
        self.assertEqual(job['command']['basis_versions']['store_mapping'],'1'*64)
        self.assertIsNone(self.repo.get(self.runner.rid)['ax_registration'])
        self.assertEqual(len(self.jobs.recent()),1)

    def test_after_local_job_commit_second_worker_cannot_allocate_another_id(self):
        with patch.object(self.repo,'change',side_effect=OSError('crash before clearing handoff')):
            with self.assertRaises(OSError):
                self.register()
        job, = self.jobs.recent()
        self.assertEqual(job['id'],self.repo.get(self.runner.rid)['external']['ax'])
        with self.assertRaises(wr.Conflict):
            self.register(original=self.run)
        self.assertEqual(self.register()['id'],job['id'])
        self.assertEqual(self.jobs.recent(),[job])

    def test_finished_handoff_does_not_recreate_a_missing_legacy_job(self):
        self.repo.change(self.runner.rid,epoch=self.runner.epoch,external={'ax':'rep-original'})
        with self.assertRaisesRegex(ValueError,'未找到本地'):
            self.register()
        self.assertEqual(self.jobs.recent(),[])

    def test_outdated_epoch_cannot_publish_a_job(self):
        self.runner.epoch -= 1
        with self.assertRaises(wr.Conflict):
            self.register()
        self.assertFalse(self.jobs.recent())
