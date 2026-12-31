"""Normal business entry, warm restart and legacy authorization boundaries."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from operating_data import automatic, bootstrap, bridge, compatibility, effective
from operating_data.audit import ReviewRequired
from operating_data.readers import checked, paths_for
from operating_data.store import Center
from test_operating_store import Fixture, LONG
import test_operating_bridge as fixture


class Bootstrap(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'settings'
        self.root.mkdir()
        self.path = self.root / 'workbench.sqlite3'
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE orders(n INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO orders VALUES(1)')
            db.commit()

    def test_launch_idempotent_no_permission_no_original_reads(self):
        before = self.path.read_bytes()
        with patch('operating_data.catalog.discover', side_effect=AssertionError('scan')), \
                patch.object(Center,'capture',side_effect=AssertionError('import')):
            bootstrap.initialize(self.root)
            first = Center(self.root)
            bootstrap.initialize(self.root)
            self.assertTrue(bootstrap.empty_automatic(self.root))
            self.assertEqual(first.owner, Center(self.root).owner)
            self.assertEqual(before, self.path.read_bytes())
            with first.reader() as db:
                for table in ('policy','intake_event','dataset','partition','ref'):
                    self.assertEqual(0,db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0])

    def test_crash_before_and_after_index_commit_same_owner(self):
        with patch.object(bootstrap,'_init',side_effect=InterruptedError):
            bootstrap.initialize(self.root)
        pending=self.root/bootstrap.PENDING
        owner=json.loads(pending.read_text('utf8'))['owner']
        with patch.object(bootstrap,'_empty_index',side_effect=InterruptedError):
            bootstrap.initialize(self.root)
        self.assertFalse((self.root/bootstrap.MARKER).exists())
        bootstrap.initialize(self.root)
        self.assertFalse(pending.exists())
        self.assertEqual(owner, Center(self.root).owner)

    def test_source_changed_after_crash_does_not_reassign_owner(self):
        with patch.object(bootstrap,'_init',side_effect=InterruptedError):
            bootstrap.initialize(self.root)
        old=self.path.with_suffix('.before')
        self.path.rename(old)
        self.path.write_bytes(old.read_bytes())
        with self.assertRaises(ReviewRequired):
            Center.create(self.root)
        self.assertTrue((self.root/bootstrap.PENDING).exists())

    def test_lost_marker_or_receipts_never_become_blank(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE odc_receipts(n INTEGER PRIMARY KEY)')
        with self.assertRaises(ReviewRequired):
            Center.create(self.root)
        self.assertFalse((self.root/bootstrap.MARKER).exists())

    def test_unknown_data_and_preexisting_folders_are_protected(self):
        (self.root/'operating_data').mkdir()
        with self.assertRaises(ReviewRequired):
            Center.create(self.root)
        self.assertFalse((self.root/bootstrap.MARKER).exists())


class BusinessAction(Fixture):
    def setUp(self):
        super().setUp()
        self.jobs,self.cid,self.rec,v,self.file=fixture.Observer._insert(self)
        self.a=v.access
        self.day=v.day
        self.rec['items'][0]['result'].update(acquisition_date=self.day,semantic_version='current')
        self.cfg=dict(enabled=True,configured=True,account_binding=self.rec['request']['account_binding'])
        self.messages=[]

    def enable(self,**flags):
        self.c.configure(self.a,flags,actor='qa',reason='approved scope')

    def select(self,use='daily',day=None):
        return automatic.preferred(self.root,day or self.day,[self.a.scope],self.cfg,
                                   self.messages.append,None,use=use)

    def test_no_grant_no_silent_setting(self):
        self.jobs.observe(self.cid,self.rec)
        self.assertIsNone(self.select())
        self.assertEqual(set(),self.c.features(self.a))
        self.assertEqual(0,self.counts()['dataset'])

    def test_legacy_on_demand_restart_never_reparse(self):
        self.jobs.observe(self.cid,self.rec)
        self.enable(daily=True)
        self.assertEqual({'daily','capture'},self.c.features(self.a))
        self.assertEqual(0,self.counts()['dataset'])
        self.assertIsNone(self.select('update'))
        self.assertIsNone(self.select(day='2026-04-01'))
        first=self.select()
        with self.c.reader() as db:
            self.assertEqual('history',db.execute('SELECT origin FROM intake_event').fetchone()[0])
            self.assertEqual({'daily':1},effective.options(db,self.a))
        self.file.rename(self.file.with_suffix('.retained'))
        with patch.object(Center,'capture',side_effect=AssertionError('recapture')):
            again=self.select()
            self.assertEqual(first.value['files'],again.value['files'])
            paths=paths_for(again.value,use='daily')
            data=checked(0,paths[0],sources=paths.choices,root=self.root)
            self.assertEqual(LONG,data['staged'][0][1]['values']['商品编码'])
            self.assertEqual(1,self.counts()['dataset'])
            self.enable(daily=False)
            self.assertIsNone(self.select())

    def test_new_receipt_automatic_background_and_single_effect(self):
        self.enable(daily=True)
        self.jobs.observe(self.cid,self.rec)
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            with bridge._lock:
                if not bridge._pending:
                    break
            time.sleep(.05)
        self.jobs.observe(self.cid,self.rec)
        with self.c.reader() as db:
            self.assertEqual([('auto','READY')],[tuple(r) for r in db.execute(
                'SELECT i.origin,d.state FROM dataset d JOIN intake_event i ON d.event_id=i.id')])
        with patch.object(Center,'capture',side_effect=AssertionError('already published')):
            self.assertEqual(self.cid,self.select().value['command_id'])
        self.assertEqual(1,self.counts()['dataset'])

    def test_explicit_off_compatibility_and_restart(self):
        self.enable(daily=True,capture=False)
        self.jobs.observe(self.cid,self.rec)
        self.assertEqual({'daily'},Center(self.root).features(self.a))
        with self.assertRaises(ReviewRequired):
            self.select()
        self.enable(capture=True,backfill=False)
        with self.assertRaises(ReviewRequired):
            self.select()
        compatibility.switch(self.c,(False,None),True,'qa','legacy')
        self.assertIsNone(self.select())
        self.assertEqual(0,self.counts()['dataset'])

    def test_old_time_unknown_not_promoted(self):
        self.rec['items'][0]['result'].pop('semantic_version')
        self.jobs.observe(self.cid,self.rec)
        self.enable(daily=True)
        with self.assertRaisesRegex(ReviewRequired,'时刻'):
            self.select()
        self.assertEqual(0,self.counts()['dataset'])

    def test_accepted_missing_receipt_held_for_original(self):
        self.enable(daily=True)
        with self.assertRaisesRegex(ReviewRequired,'原任务'):
            self.select()
        self.assertEqual(0,self.counts()['dataset'])

    def test_changed_authority_after_opening(self):
        self.jobs.observe(self.cid,self.rec)
        self.enable(daily=True)
        cfg=self.jobs.path.parent/'component-state/config/portable.config.json'
        doc=json.loads(cfg.read_text('utf-8-sig'))
        doc['tenantBinding']['accountId']='someoneElse'
        cfg.write_text(json.dumps(doc),'utf8')
        with self.assertRaises(ReviewRequired):
            self.select()
        self.assertEqual(0,self.counts()['dataset'])
