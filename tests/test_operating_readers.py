from copy import deepcopy
from pathlib import Path
import pickle
from unittest.mock import patch

from aoxiang_acquisition import manifest,verify_loaded
from operating_data import compare,readers,parallel
from operating_data.audit import ReviewRequired
import test_operating_bridge as fixtures
from test_operating_store import Fixture


class Reading(Fixture):
    def setUp(self):
        super().setUp()
        jobs,cid,rec,self.v,self.path=fixtures.Observer._insert(self)
        self.job=dict(jobs.get(cid),record=rec)
        self.folder=jobs.path.parent/'component-state'
        self.ref=self.c.capture(self.v,self.path)

    def enable(self,**flags):
        self.c.configure(self.v.access,flags,actor='QA',reason='test')

    def read(self):
        return manifest(self.job,self.folder,use='daily')

    def check(self,value):
        items=readers.paths_for(value,use='daily')
        return readers.checked(0,items[0],sources=items.choices,root=self.root)

    def test_disabled_legacy_and_shadow_is_transient(self):
        self.assertNotIn('operating',self.read()['files'][0])
        self.enable(shadow=True)
        value=self.read()
        rec=self.check(value)
        self.assertEqual(3,rec['_shadow']['proof']['rows'])
        self.assertNotIn('operating',rec['report'])
        self.assertEqual(rec.pop('_shadow')['value'],rec)
        pair=parallel.Pair(rec,{'cannot-be-persisted':1})
        self.assertIs(type(pickle.loads(pickle.dumps(pair))),dict)
        self.path.rename(self.path.with_suffix('.absent'))
        with self.assertRaises(ValueError):
            self.read()

    def test_active_frozen_automatic_by_scope_only(self):
        self.enable(daily=True)
        self.path.rename(self.path.with_suffix('.absent'))
        value=self.read()
        rec=self.check(value)
        self.assertEqual(self.ref,rec['report']['operating']['ref'])
        intake={'files':[rec['report']],'hashes':{str(self.path):self.v.source_sha}}
        verify_loaded(value,{'intake':intake})
        with patch('data_location.root',return_value=self.root):
            self.assertEqual(intake['hashes'],readers.version_files(intake))
        rec['report'].pop('operating')
        with self.assertRaises(ValueError):
            verify_loaded(value,{'intake':intake})
        with self.assertRaises(ReviewRequired):
            readers.paths_for(value,use='strategy')
        fake=deepcopy(value)
        fake['context']['day']='2026-09-03'
        with self.assertRaises(ReviewRequired):
            self.check(fake)
        fake=deepcopy(value)
        fake['files'][0]['file']=str(self.root.parent/'elsewhere'/'command-files'/self.v.operation/self.path.name)
        self.assertTrue(self.check(fake)['report']['error'])
        self.enable(daily=False)
        self.assertTrue(self.check(value)['report']['error'])

    def test_same_command_event_change_cannot_replace_or_create_valid_version(self):
        self.enable(daily=True)
        self.job['record']['items'][0]['result']['collected_at']='2026-01-02T12:00:00+08:00'
        with self.assertRaisesRegex(ReviewRequired,'冲突'):
            self.read()
        self.assertEqual(1,self.counts()['incident'])
        self.assertEqual(1,self.counts()['dataset'])
        self.assertEqual(self.ref,self.c.reference(self.v))

    def test_duplicates_loss_conflicts_and_type(self):
        def record(i,v):
            return {'sheet':'表','path':'a','row':i,'values':{'数量':v}}
        r,s,t=record(2,0),record(3,0),record(4,None)
        staged=[(('001','0001'),v) for v in (r,s,t)]
        conflicts=[dict(variants=[r,t],choice=1)]
        kinds=[x[3] for x in compare.source_map(staged,[],conflicts)]
        self.assertEqual(['冲突排除','重复合并','采用'],kinds)
        with self.assertRaises(ReviewRequired):
            compare.source_map(staged,[r],[])
        raw={'verified_stores':{'001':{'rows':3}}}
        log=compare.MergeLog({'a':raw})
        with self.assertRaises(ReviewRequired):
            log.check([],conflicts)
        log.merged(s,r)
        log.check([],conflicts)
        self.assertEqual({'sources':[['表','a','表',2]],'rows':[[3,0]]},raw['merged'])
        for x in [False,'0',-0.0,None,-1]:
            with self.assertRaises(ReviewRequired):
                compare.result({'rows':[r]},{'rows':[record(2,x)]})

    def test_sequential_workers_keep_production_timestamp_and_check_all_business_dates(self):
        a=dict(rows=[dict(created='2026-06-01',qty=1)],created='2026-06-15T11:34:59',day='2026-06-15')
        b={**a,'created':'2026-06-15T11:35:01'}
        self.assertEqual(0,compare.result(a,b)['differences'])
        self.assertEqual('2026-06-15T11:34:59',a['created'])
        for altered in [{**b,'day':'2026-06-14'},{**b,'rows':[dict(created='2026-06-02',qty=1)]},
                        {**b,'created':None},{**b,'created':'待核'},dict(rows=a['rows'],day=a['day'])]:
            with self.assertRaises(ReviewRequired):
                compare.result(a,altered)

    def test_twin_has_no_publish_capability(self):
        calls=[]
        def pure(loaded,store,settings,*a,**kw):
            calls.append((store,settings.copy()))
            settings.clear()
            return {'rows':loaded['normalized']}
        rec={'normalized':[1],'_operating_shadow':{'normalized':[2]}}
        with patch('batch_service.calculate_store',pure),self.assertRaises(ReviewRequired):
            parallel.calculate(rec,'001',{'x':2},None,lambda t:None,None)
        self.assertEqual([('001',{'x':2})]*2,calls)
        self.assertIn('_operating_shadow',rec)

    def test_duplicate_coordinates_are_exact_across_sheets_and_repeated_save(self):
        import json
        raw={'verified_stores':{'s':{'rows':15000}}}
        log=compare.MergeLog({'a':raw})
        selected=[dict(sheet='旧',path='a',row=n) for n in range(2,1877)]
        expected={}
        for n,source in enumerate(selected):
            for j in range(1,8):
                target=dict(source,row=n+2+1875*j)
                log.merged(target,source)
                expected['旧',target['row']]=('a','旧',source['row'])
        log.check(selected,[])
        packed=json.dumps(raw['merged'],ensure_ascii=False)
        self.assertLess(len(packed),512)
        self.assertEqual(dict(compare.merge_links(json.loads(packed))),expected)
        log.check(selected,[])
        self.assertEqual(packed,json.dumps(raw['merged'],ensure_ascii=False))
        damaged=deepcopy(raw['merged'])
        damaged['ranges'][0][2]+=1
        with self.assertRaises(ReviewRequired):
            list(compare.merge_links(damaged))

    def test_unaligned_duplicates_keep_distinct_sources_and_detect_bad_coordinates(self):
        raw={'verified_stores':{'s':{'rows':500}}}
        log=compare.MergeLog({'a':raw})
        expected={}
        for i in reversed(range(500)):
            source=dict(path='b' if i%3==0 else 'c',sheet='跨表'+str(i%5),row=i%13+2)
            rec=dict(path='a',sheet='表'+str(i%2),row=i//2+2)
            log.merged(rec,source)
            expected[rec['sheet'],rec['row']]=(source['path'],source['sheet'],source['row'])
        log.check([],[])
        self.assertEqual(dict(compare.merge_links(raw['merged'])),expected)
        self.assertEqual(dict(compare.merge_links({'rows':[[4,0]],'sources':[['X','old','Y',2]]})),
                         {('X',4):('old','Y',2)})
        with self.assertRaises(ReviewRequired):
            list(compare.merge_links({'rows':[[4,-1]],'sources':[['X','old','Y',2]]}))
        with self.assertRaises(ReviewRequired):
            list(compare.merge_links({'rows':[[2,0],[2,0]],'sources':[['X','old','Y',2]]}))
