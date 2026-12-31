"""Concurrent request previews, impact scopes, authority races and new receipts."""
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import patch

from aoxiang_jobs import Jobs
from operating_data import scope,availability
from operating_data.audit import ReviewRequired
from operating_data.eligibility import local_authority
from operating_data.identity import Access
from test_operating_store import Fixture
import test_operating_bridge as fixture


class Requests(Fixture):
    def setUp(self):
        super().setUp()
        self.jobs,cid,record,self.event,self.file=fixture.Observer._insert(self)
        self.jobs.observe(cid,record)
        self.ref=self.c.capture(self.event,self.file)
        self.day=self.event.day
        self.codes=['0001','0002','0003','0004']
        cfg=self.jobs.path.parent/'component-state/config/portable.config.json'
        doc=json.loads(cfg.read_text('utf-8-sig'))
        self.targets=[dict(buyerWarehouseCode=k) for k in self.codes]
        cfg.write_text(json.dumps(dict(doc,targets=self.targets)),'utf8')
        self.cfg=dict(enabled=True,configured=True,targets=self.targets,store_mapping_version='v',
                      account_binding=record['request']['account_binding'])
        auth=local_authority(self.root)
        self.scopes=[Access('ax',auth.account,k,'replenishment') for k in self.codes]
        self.c.configure_many(self.scopes,dict(daily=True),actor='QA',reason='test')
        clock=patch('work_repository.today',return_value=self.day)
        clock.start()
        self.addCleanup(clock.stop)

    def snapshot(self,**options):
        return availability.snapshot(self.root,self.day,codes=self.codes,**options)

    def create(self):
        rows=scope.eligible(self.snapshot(),scope.FILL)
        return scope.Request.preview(self.root,self.day,'daily',scope.FILL,rows)

    def test_only_missing_and_uncertain_request(self):
        request=self.create()
        self.assertEqual(('0002','0003','0004'),request.codes)
        self.assertEqual('reuse',request.policy)
        job=request.register(self.jobs,self.cfg,request.codes,request.policy)
        self.assertEqual('PREPARED',job['state'])
        self.assertEqual(list(request.codes),job['command']['scope']['warehouse_codes'])
        for row in self.snapshot()[1:]:
            self.assertEqual(job['id'],row['command'])
            self.assertTrue(row['pending'])
        self.assertFalse(scope.eligible(self.snapshot(),scope.FILL))
        self.assertRaises(ReviewRequired,request.register,self.jobs,self.cfg,request.codes,request.policy)
        self.assertEqual(1,len(self.jobs.unfinished()))

    def test_two_windows_register_once(self):
        from concurrent.futures import ThreadPoolExecutor
        first,second=self.create(),self.create()
        def run(req):
            try:
                return req.register(Jobs(self.jobs.path),self.cfg,req.codes,req.policy)['state']
            except ReviewRequired:
                return 'blocked'
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(['PREPARED','blocked'],sorted(pool.map(run,[first,second])))
        self.assertEqual(1,len(self.jobs.unfinished()))

    def test_no_side_effect_on_preflight_changes(self):
        req=self.create()
        self.assertRaises(ReviewRequired,req.register,self.jobs,self.cfg,req.codes[:-1],req.policy)
        self.assertRaises(ReviewRequired,req.register,self.jobs,self.cfg,req.codes,'refresh')
        cfg=deepcopy(self.cfg)
        cfg['account_binding']['account_id']='b'
        self.assertRaises(ReviewRequired,req.register,self.jobs,cfg,req.codes,req.policy)
        self.c.configure(self.scopes[2],dict(daily=False),actor='a',reason='disabled')
        self.assertRaises(ReviewRequired,req.register,self.jobs,self.cfg,req.codes,req.policy)
        self.assertFalse(self.jobs.unfinished())

    def test_permission_batch_is_one_transaction(self):
        expected=[self.c.features(a) for a in self.scopes]
        self.c.configure(self.scopes[3],dict(history=True),actor='qa',reason='stale')
        self.assertRaises(ReviewRequired,self.c.configure_many,self.scopes,dict(daily=False),
                          actor='qa',reason='conflict',expected=expected)
        self.assertTrue(all('daily' in self.c.features(a) for a in self.scopes))

    def test_update_not_whole_batch(self):
        one=self.snapshot()[1:2]
        request=scope.Request.preview(self.root,self.day,'daily',scope.UPDATE,one)
        self.assertEqual('refresh',request.policy)
        job=request.register(self.jobs,self.cfg,request.codes,request.policy)
        self.assertEqual(['0002'],job['command']['scope']['warehouse_codes'])
        self.assertEqual(['0003','0004'],[r['scope'] for r in scope.eligible(self.snapshot(),scope.FILL)])

    def test_same_contents_other_task_change_account_or_day(self):
        prev=dict(operating=dict(ref=self.ref,mode='active',use='daily'),path=str(self.file),
                  verified_stores={'0001':{}})
        digest=self.event.source_sha
        before=dict(files=[prev],hashes={str(self.file):digest})
        def match(ref):
            incoming=dict(prev,operating=dict(ref=ref,use='update',mode='active'))
            return scope.same_evidence(before,incoming,digest,self.root,None)
        self.c.configure_many(self.scopes,dict(daily=True,update=True),actor='QA',reason='test')
        another=self.c.capture(replace(self.event,operation='other',task='other'),self.file)
        self.assertNotEqual(self.ref['dataset'],another['dataset'])
        self.assertTrue(match(another))
        with self.assertRaises(ReviewRequired):
            match(dict(self.ref,dataset='other'))
        self.assertFalse(match(dict(self.ref,day='2000-01-01')))
        self.assertFalse(match(dict(self.ref,access=dict(self.ref['access'],account='other'))))
        self.assertFalse(match(dict(self.ref,owner='other')))
        self.assertFalse(match(dict(self.ref,source_sha='new-digest')))

    def test_warehouse_impact(self):
        sd,hb='山东仓','河北仓'
        routes={'1':dict(primary=sd),'2':dict(primary=hb),'3':dict(primary=sd,secondary=hb)}
        before={sd:dict(revision='s1'),hb:dict(revision='h1')}
        after={sd:dict(revision='s1'),hb:dict(revision='h2')}
        changed,impact,unknown=scope.catalog_impact(['1','2','3','4'],routes,before,after)
        self.assertEqual({hb:('h1','h2')},changed)
        self.assertEqual({'2':[hb],'3':[hb]},impact)
        self.assertEqual(['4'],unknown)
