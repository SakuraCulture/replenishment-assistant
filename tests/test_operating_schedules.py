from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

from aoxiang_acquisition import manifest
from operating_data import schedules
from operating_data.audit import ReviewRequired
from scheduled_replenishment import Repository
import test_operating_bridge as fixtures
from test_operating_store import Fixture


class Schedule(Fixture):
    def setUp(self):
        super().setUp()
        jobs,cid,rec,v,path=fixtures.Observer._insert(self)
        jobs.observe(cid,rec)
        self.c.configure(v.access,{'scheduled':True},actor='qa',reason='demo')
        self.ref=self.c.capture(v,path)
        self.sales=manifest(jobs.get(cid),jobs.path.parent/'component-state',use='scheduled')
        self.repo=Repository(self.root/'workbench.sqlite3',lambda:datetime.fromisoformat(v.collected))
        self.repo.ensure()
        with self.repo.db(True) as db:
            r=self.repo._create(db,{},'manual:qa',self.repo.clock())
        self.id=r['id']
        self.repo.change(self.id,state='RUNNING',external={'ax':cid})

    def save(self):
        self.repo.save_value(self.id,'sales',self.sales,0)

    def check(self):
        schedules.check(self.repo,self.repo.get(self.id))

    def test_preserve_successes_and_reject_conflicting_content(self):
        new=deepcopy(self.sales)
        first,=new['files']
        new['files']=[dict(warehouse_code='B',index=1,file='b',sha256='0'*64)]
        both=schedules.extend(self.sales,new)
        self.assertEqual(['0001','B'],[f['warehouse_code'] for f in both['files']])
        new['files'].append(dict(first,sha256='a'*64))
        with self.assertRaises(ReviewRequired):
            schedules.extend(self.sales,new)
        with self.assertRaises(ReviewRequired):
            schedules.extend(self.sales,dict(self.sales,command_id='other'))

    def test_ack_lost_same_value_redelivered_and_main_receipt_loss(self):
        with patch('operating_data.bindings.reconcile',side_effect=OSError('interrupted')):
            self.save()
        self.save()
        self.check()
        with self.repo.db(True) as db:
            self.assertEqual(1,db.execute('SELECT count(*) FROM odc_receipts').fetchone()[0])
            db.execute('DELETE FROM odc_receipts')
        with self.assertRaises(ReviewRequired):
            self.check()
        with self.assertRaises(ReviewRequired):
            self.save()

    def test_changed_day_or_command_and_unpublished_receipt(self):
        self.repo.change(self.id,day='2026-04-01')
        with self.assertRaises(ReviewRequired):
            self.save()
        self.assertFalse(self.repo.digests(self.id))
        self.repo.change(self.id,day=self.v.day)
        with patch('operating_data.bindings.attach',side_effect=OSError('fail before commit')):
            with self.assertRaises(OSError):
                self.save()
        self.assertFalse(self.repo.digests(self.id))
        self.save()
        self.check()

    def test_missing_partition_or_run_mapping_is_not_resolved_by_latest(self):
        self.save()
        file,_=self.c.locate(self.v.month)
        absent=file.with_suffix('.offline')
        file.rename(absent)
        try:
            with self.assertRaises((ReviewRequired,OSError)):
                self.check()
        finally:
            absent.rename(file)
        self.check()
        self.repo.change(self.id,operating={})
        with self.assertRaises(ReviewRequired):
            self.check()
