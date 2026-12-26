"""Local, isolated authority, reuse and conflict boundaries for r128."""
from copy import deepcopy
import json
from unittest.mock import patch

from aoxiang_acquisition import manifest
from operating_data.audit import ReviewRequired
from operating_data import availability as available
from operating_data.eligibility import observation, local_authority
from operating_data.picker import confirm
from operating_data.receipts import ax_event
from operating_data.readers import checked, paths_for
from test_operating_store import Fixture, LONG
import test_operating_bridge as fixture


class Scope(Fixture):
    def setUp(self):
        super().setUp()
        jobs, cid, rec, _, self.file = fixture.Observer._insert(self)
        self.day = self.v.day
        self.code = self.a.scope
        self.folder = jobs.path.parent / 'component-state'
        self.cfg = self.folder / 'config/portable.config.json'
        self.rec = rec
        self.job = jobs.get(cid)
        rec['items'][0]['result'].update(acquisition_date=self.day, semantic_version='1.0')
        jobs.observe(cid,rec)
        self.job=jobs.get(cid)
        self.event=ax_event(self.job,0)
        self.ref=self.c.capture(self.event,self.file)
        self.enable(daily=True)

    def enable(self,**flags):
        self.c.configure(self.event.access,flags,actor='test',reason='offline')

    def selected(self,**opts):
        return available.snapshot(self.root,self.day,**opts)[0]

    def confirm(self,source):
        return confirm(self.root,self.day,'daily',[source],lambda _:None,None,automatic=True)

    def configure(self, *, account='a', **target):
        doc=json.loads(self.cfg.read_text('utf-8-sig'))
        doc['tenantBinding']['accountId']=account
        doc['targets'][0].update(target)
        self.cfg.write_text(json.dumps(doc),'utf-8')

    def test_local_read_reopen_no_file_no_reparse(self):
        self.file.rename(self.file.with_suffix('.moved'))
        with patch('operating_data.store.Center.capture',side_effect=AssertionError('recapture')):
            for _ in range(2):
                row=self.selected()
                self.assertEqual(available.AVAILABLE,row['state'],row)
                current=row['version']
                self.assertEqual(self.ref,current['proof'])
                value=self.confirm(current)
                paths=paths_for(value,use='daily')
                data=checked(0,paths[0],sources=paths.choices,root=self.root)
                self.assertEqual(3,len(data['staged']))
                self.assertEqual(LONG,data['staged'][0][1]['values']['商品编码'])
        self.assertEqual(1,self.counts()['dataset'])

    def test_mapping_between_acceptance_and_dispatch(self):
        from operating_data.eligibility import calculation_scope
        proof=self.confirm(self.selected()['version'])['files'][0]['operating']
        calculation_scope(self.root,[proof],[self.code])
        self.configure(buyerWarehouseId='moved')
        self.assertRaises(ReviewRequired,calculation_scope,self.root,[proof],[self.code])
        self.assertRaises(ReviewRequired,calculation_scope,self.root,[proof],[self.code],continuing=True)

    def test_revoke_and_grant_not_same_preview(self):
        prior=self.selected()['version']
        self.enable(daily=False)
        self.assertEqual(available.REVIEW,self.selected()['state'])
        self.enable(daily=True)
        self.assertRaises(ReviewRequired,self.confirm,prior)
        self.confirm(self.selected()['version'])

    def test_changed_binding_or_target(self):
        prior=self.selected()['version']
        for change in [dict(account='other'),dict(buyerWarehouseId='other'),dict(enabled=False)]:
            self.configure(**change)
            self.assertEqual(available.REVIEW,self.selected(codes=[self.code])['state'])
            self.assertRaises(ReviewRequired,self.confirm,prior)
            self.assertRaises(ReviewRequired,manifest,self.job,self.folder,use='daily')

    def test_duplicate_receipt_and_conflict(self):
        prior=self.selected()['version']
        self.assertEqual(self.ref,self.c.capture(self.event,self.file))
        job=deepcopy(self.job)
        job['record']['items'][0]['result']['rows']+=1
        self.assertRaises(ReviewRequired,self.c.capture,ax_event(job,0),self.file)
        self.assertEqual(available.REVIEW,self.selected()['state'])
        self.assertRaises(ReviewRequired,self.confirm,prior)
        self.assertGreater(self.c.verify(self.ref,self.event.access,'history')['rows'],0)
        self.assertEqual(1,self.counts()['dataset'])

    def test_identity_and_role(self):
        self.assertEqual(available.REVIEW,self.selected(use='strategy')['state'])
        self.enable(strategy=True)
        self.assertEqual(available.AVAILABLE,self.selected(use='strategy')['state'])
        job=deepcopy(self.job)
        job['record']['fingerprint']='X'
        self.assertRaises(ReviewRequired,manifest,job,self.folder,use='daily')
        self.assertRaises(ReviewRequired,available.check_selection,self.root,self.day,'daily',
                          [self.selected()['version']]*2,lambda _:None,None)

    def test_do_not_use_damaged_projection(self):
        row=self.selected()['version']
        choice=self.confirm(row)
        paths=paths_for(choice,use='daily')
        with self.c.month_writer(self.c.locate(self.event.month),'inject') as db:
            self.assertEqual(1,db.execute('UPDATE scalar_view SET value=zeroblob(length(value))').rowcount)
        self.assertRaises(ReviewRequired,self.c.verify,self.ref,self.event.access,'daily')
        data=checked(0,paths[0],sources=paths.choices,root=self.root)
        self.assertTrue(data['report']['error'])
        self.assertFalse(data.get('staged'))

    def test_no_implicit_repair_on_strategy_refresh(self):
        self.enable(strategy=True,capture=True)
        with patch('operating_data.store.Center.capture',side_effect=AssertionError()):
            v=manifest(self.job,self.folder,use='strategy')
            self.assertIn('operating',v['files'][0])
        self.assertEqual('a',self.job['command']['account_binding']['account_id'])
        self.assertEqual('qa',local_authority(self.root).merchant)

    def test_missing_times_and_older_receipts(self):
        result=self.rec['items'][0]['result']
        at=observation(self.day,result)[0]
        self.assertTrue(at)
        for extra in [dict(acquisition_date=None),dict(semantic_version=None),
                      dict(stock_at=self.day+'T00:00:00'),dict(stock_at='bad'),
                      dict(inventory_at='2026-04-01T08:00+08:00'),
                      dict(stock_at=at,inventory_at=self.day+'T01:00+08:00')]:
            self.assertFalse(observation(self.day,dict(result,**extra))[0])
        first=self.selected()['version']
        older=dict(first,observed='2000',content='different')
        self.assertEqual(first,available.rank([first,older])[0])
        self.assertEqual(first,available.rank([older,first])[0])
        self.assertIsNone(available.rank([first,dict(older,observed='')])[0])
        self.assertIsNone(available.rank([first,dict(older,observed=at)])[0])
        self.assertEqual(available.FROZEN,self.selected(frozen={self.code:older})['state'])

    def test_provider_time_not_file_time(self):
        from strategy_attainment import resolve
        old=dict(digest='a',at='2026-03-31T00:00:00+08:00',key='a')
        new=dict(digest='b',at='2026-03-31T00:00:12+08:00',key='b')
        self.assertIsNone(resolve([dict(old,at='')])[0])
        self.assertEqual(new,resolve([new,old])[0])
        self.assertIsNone(resolve([old,dict(new,at=old['at'])])[0])
        self.assertEqual(old,resolve([old,new],'a')[0])
