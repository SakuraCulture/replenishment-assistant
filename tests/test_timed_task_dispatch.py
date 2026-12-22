"""Durable dispatch order, prerequisites and idempotent takeover."""
from datetime import datetime,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scheduled_replenishment import Repository,TZ
from timed_exports import Repository as ReportRepository
from timed_task_dispatch import Dispatch
from timed_task_plan import KINDS
from work_repository import Repository as Work


class UnifiedDispatchTests(TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folder=Path(root.name)
        self.now=datetime(2026,11,30,6,29,tzinfo=TZ)
        self.clock=lambda:self.now
        self.restock=Repository(Work(root.name).path,self.clock)
        self.dispatch=Dispatch(self.restock)
        self.reports=ReportRepository(self.folder/'timed_reports.sqlite3',self.clock)

    def task(self,kind,key,**values):
        return {'kind':kind,'id':key,'name':KINDS[kind],'enabled':True,'retry':False,**values}

    def report(self,key,retry=False):
        return self.task('report',key,retry=retry,spec={'name':key,'type':'sku_completion','date_rule':'today',
                                                        'directory':str(self.folder),'wait_minutes':5})

    def schedule(self,tasks,start):
        return {'name':'周计划','time':'06:30','kind':'weekly','weekdays':[0,1],'enabled':True,
                'tasks':tasks,'start':start}

    def due(self):
        self.dispatch.plans.due()
        self.dispatch.recover_and_handoff(self.reports)

    def test_start_position_weekday_scope_and_restart(self):
        restock=self.task('restock','restock',presets={'0':{'id':'monday'},'1':{'id':'tuesday'}},
                          template={'workers':2,'reuse_verified_bindings':True})
        stockout=self.task('stockout','stockout',mode='warehouse',warehouses=['河北仓'])
        self.dispatch.plans.save(self.schedule([self.report('before'),restock,stockout,self.report('after')],'restock'))
        self.now+=timedelta(days=1,minutes=1)
        self.due()
        self.assertEqual([r['schedule']['plan_id'] for r in self.restock.workbench_candidates()],['monday','tuesday'])
        self.assertEqual([p['plan']['name'] for p in self.reports.runs()],['after','after'])
        self.assertEqual(len(self.dispatch.queue.entries()),2)
        ids={r['id'] for r in self.reports.runs()}
        self.dispatch=Dispatch(self.restock)
        self.due()
        self.assertEqual({r['id'] for r in self.reports.runs()},ids)

    def test_old_restock_task_without_options_does_not_block_other_tasks(self):
        restock = self.task('restock','restock',presets={'0':{'id':'monday','stores':[{'code':'T','name':'测试店'}]}})
        report = self.report('following-report')
        self.dispatch.plans.save(self.schedule([restock, report], restock['id']))
        self.now += timedelta(minutes=1)
        self.due()
        run, = self.restock.workbench_candidates()
        self.assertEqual(run['schedule']['plan_id'], 'monday')
        self.assertEqual(run['schedule']['workers'], 2)
        self.assertEqual(run['schedule']['_dispatch']['preset'], restock['presets']['0'])
        self.assertEqual([r['plan']['name'] for r in self.reports.runs()], ['following-report'])
        self.dispatch = Dispatch(self.restock)
        self.due()
        self.assertEqual([r['id'] for r in self.restock.workbench_candidates()], [run['id']])
        self.assertEqual(len(self.reports.runs()), 1)

    def test_only_ready_normal_runs_first_before_opted_in_retry(self):
        first,second,third=(self.report(key,retry) for key,retry in
                            (('等待前置',False),('允许补跑',True),('保持失败',False)))
        self.dispatch.plans.save(self.schedule([first,second,third],first['id']))
        self.now+=timedelta(minutes=1)
        self.due()
        for run in self.reports.runs():
            if run['plan']['name']!='等待前置':
                claimed=self.reports.claim(run['id'])
                self.reports.change(run['id'],claimed['epoch'],state='REVIEW',message='模拟失败')
        def ready(run):
            if run['plan']['name']=='等待前置':
                raise ValueError('缺河北仓资料')
        with patch('timed_task_dispatch.Dispatch.prepare_restock'):
            from types import SimpleNamespace
            result=self.dispatch.ready(self.reports,SimpleNamespace(ready=ready),None)
        self.assertEqual(result[1]['plan']['name'],'允许补跑')
        self.assertTrue(result[-1])
        held=next(r for r in self.reports.runs() if r['plan']['name']=='等待前置')
        self.assertEqual(held['epoch'],0)
        self.assertIn('缺河北仓',held['message'])
        retry=self.reports.request(result[1]['id'],automatic=True)
        self.assertEqual(retry['id'],result[1]['id'])
        self.now+=timedelta(days=1)
        self.due()
        ready=self.dispatch.ready(self.reports,SimpleNamespace(ready=lambda run:None),None)
        self.assertFalse(ready[-1])
        self.assertEqual(ready[1]['plan']['name'],'等待前置')

    def test_pending_unified_handoff_is_visible_without_creating_a_run(self):
        from joined_schedule import collections
        task=self.task('restock','restock',presets={'0':{'id':'monday','stores':[{'code':'T','name':'测试店'}]}})
        self.dispatch.plans.save(self.schedule([task,self.report('after')],task['id']))
        self.now+=timedelta(minutes=1)
        self.dispatch.plans.due()
        def rows():
            return collections(self.folder,self.restock,self.reports,None,None)[0]
        pending,=rows()
        self.assertEqual(pending[:3],('补货登记','2026-11-30 06:30','已排队'))
        self.assertEqual(rows(),[pending])
        self.assertFalse(self.restock.workbench_candidates())
        self.due()
        live,=[row for row in rows() if row[0].startswith('补货')]
        self.assertEqual((live[0],live[4]),('补货',pending[4]))

    def test_existing_daily_registration_keeps_its_original_number(self):
        spec={'name':'旧安排','kind':'weekly','weekdays':[0,1],'time':'06:30','enabled':True,
              'plan_id':'old','reuse_verified_bindings':True,'workers':2}
        self.restock.save_schedule(spec)
        self.now+=timedelta(minutes=1)
        self.restock.register_due()
        _,_,rid,_,_=self.restock.triggers.pending()[0]
        self.due()
        self.assertEqual([old['id'] for old in self.restock.workbench_candidates()],[rid])
        self.now+=timedelta(days=1)
        self.due()
        self.assertEqual(len(self.restock.workbench_candidates()),2)
