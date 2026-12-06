import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import daily_policy as policy
import policy_progress as progress
import policy_targets as targets
import scheduled_execution as scheduled
import special_plans as plans
from test_daily_policy import result
from test_scheduled_replenishment import fixture


class DailyPlan(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)

    def rows(self, content):
        path=self.folder/'test.csv'
        path.write_text(content,encoding='utf-8-sig')
        return targets.read_import(path,mode=plans.LINE_PLAN,detail=True)

    def test_old_template_requires_unambiguous_quantity(self):
        for header,goal in (('新增数量','新增数量'),('目标持有量','持有下限')):
            row,=self.rows('门店编码,商品编码,库存单位,'+header+'\n001,002,箱,11')
            self.assertEqual((row['store'],row['sku'],row['goal_type'],row['target']),('001','002',goal,'11'))
        self.assertIn('error',self.rows('门店编码,商品编码,目标数量\nA,B,10')[0])
        self.assertIn('error',self.rows('门店编码,商品编码,新增数量,目标类型\nA,B,10,持有下限')[0])

    def test_conflict_when_type_differs(self):
        rows=self.rows('门店编码,商品编码,目标数量,目标类型\nA,B,10,持有下限\nA,B,10,新增数量')
        targets.import_review(rows,detail=True,stores=['A'],products=['B'])
        self.assertTrue(all(r.get('conflict') and not r.get('duplicate') for r in rows))

    def test_frozen_jobs_and_legacy_policy(self):
        work,schedule,*_=fixture(self.folder)
        now=plans.instant(plans.now())
        day=now.date().isoformat()
        lines=[dict(store=s,sku='A',warehouse='山东仓',goal_type=k,target='24')
               for s,k in [('A','新增数量'),('B','持有下限')]]
        value=dict(kind='policy',title='两店',execution='daily',mode=plans.LINE_PLAN,
                   lines=lines,stores=['A','B'],start=(now-timedelta(days=1)).isoformat(),
                   end=(now+timedelta(days=3)).isoformat())
        key=plans.publish(work.path,value,'验收')
        plans.set_enabled(work.path,'policy',True)
        frozen=scheduled.freeze(self.folder,schedule,day)['jobs']
        self.assertEqual(frozen['B']['daily_policies'][0]['kind'],'holding')
        a,b=[policy.apply(result(*frozen[s]['daily_policies']))['rows'][0] for s in ('A','B')]
        self.assertEqual([policy.sem.order_quantity(d) for d in (a,b)],[24,18])
        for missing in ('K','L'):
            r=result(*frozen['B']['daily_policies'])
            r['rows'][0][missing]=None
            self.assertIn('待核',policy.apply(r)['daily_policy']['issues'][0]['reason'])
        lines[0]['target']='7'
        plans.publish(work.path,value,'验收',plan=key,expected=1,reason='改量')
        newer=scheduled.freeze(self.folder,schedule,day)['jobs']
        self.assertEqual(frozen['A']['daily_policies'][0]['chosen'],'24')
        self.assertEqual(newer['A']['daily_policies'][0]['chosen'],'7')
        with plans.connection(work.path) as db:
            with self.assertRaisesRegex(ValueError,'重新计算'):
                progress.publish(db,dict(store='A',rows=[a],effective_settings=frozen['A']),
                                 [dict(warehouse='山东仓')],day)
        old=dict(value,mode='持有下限',maintain=False,lines=[{k:v for k,v in lines[0].items() if k!='goal_type'}])
        legacy=plans.publish(work.path,old,'验收')
        with plans.connection(work.path) as db:
            t=next(t for t in progress.freeze(db,['A'],day)['A'] if t['plan']==legacy)
        self.assertEqual((t['kind'],t['maintain'],t['mode']),('holding',False,'持有下限'))
        self.assertNotIn('goal_type',t)
