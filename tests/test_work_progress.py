"""Progress may describe work, never trigger an action or infer an unverified result."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

import performance_log
from work_progress import Pulse,Rates,combined,listening,report
from work_feedback import ax_facts,accept_job,process_note,event,allocation_facts,count_local


class WorkProgress(unittest.TestCase):
    def stable(self,n=10):
        history=Rates()
        for _ in range(n):
            history.remember('upload','mixed',12,120,24)
        return history

    def pulse(self,n=10):
        p=Pulse(30,'upload','mixed',120,self.stable(n))
        p.enter('run',34)
        p.measure(1,12,36)
        p.measure(2,12,38)
        return p

    def test_no_forecast_without_history_or_no_recent_throughput(self):
        self.assertIsNone(self.pulse(9).estimate(38))
        h=self.stable()
        for filters in (('upload','SD',12,120),('upload','mixed',12,1000),
                        ('upload','mixed',120,120),('receipt','mixed',12,120),('upload','mixed',12,0)):
            self.assertFalse(h.similar(*filters))
        p=Pulse(0,'upload','mixed',120,h)
        p.enter('run',1)
        p.measure(1,12,3)
        self.assertIsNone(p.estimate(3))
        p.measure(2,12,5)
        self.assertEqual(p.estimate(5),(18,24))
        self.assertEqual(p.estimate(8),(15,21))
        self.assertIsNone(p.estimate(20))
        self.assertIsNone(p.estimate(30))

    def test_outlier_and_change_of_scope_withdraw_the_old_estimate(self):
        p=self.pulse()
        self.assertIsNotNone(p.estimate(39))
        p.measure(3,12,45)
        self.assertIsNone(p.estimate(45))
        p.measure(1,6,47)
        self.assertEqual((p.current,p.total),(1,6))
        self.assertIsNone(p.estimate(47))
        for blocked in ('platform','resource','recover','manual','arrival','stop'):
            p=self.pulse()
            p.enter(blocked,39,'test')
            self.assertIsNone(p.estimate(39))
            self.assertNotIn('约剩',p.timing(40))
            p.enter('run',42)
            self.assertIsNone(p.estimate(42))

    def test_parallel_later_warehouse_and_serial_sums(self):
        self.assertEqual(combined([[(2,9),(5,7)],[(1,4)]]),(6,13))
        self.assertIsNone(combined([[(1,4),None]]))
        self.assertIsNone(combined([[],[(1,4)]]))
        p=self.pulse()
        p.origins['pools']={'山东仓':self.pulse(),'河北仓':self.pulse()}
        p.origins['pools']['河北仓'].enter('queue',38)
        self.assertIsNone(p.estimate(39))
        p.origins['pools']['河北仓'].finish(40,success=False)
        self.assertEqual(p.estimate(40),(16,22))

    def test_elapsed_by_state_and_no_heartbeat_progress(self):
        p=self.pulse()
        query=dict(kind='query',wait=True,reason='查原单',milestone='same',next_check=2000)
        event(p,query,42)
        for t in [45,57,72,102,162]:
            event(p,query,t)
            process_note(p,'正在等待平台核对原任务',t+1)
            self.assertEqual((p.advanced_at,p.queried_at,p.response_at),(42,t,t+1))
        self.assertEqual(p.times(163),dict(queue=4,run=8,platform=121))
        self.assertEqual(p.quiet(163),121)
        text=p.timing(163,alive=True,wall=1999)
        for phrase in ['无新结果','最近查回','作业线程在运行','耗时较长','下次检查']:
            self.assertIn(phrase,text)
        self.assertIn('已到检查时间',p.timing(163,wall=2001))
        self.assertEqual(p.advanced_at,42)
        p.finish(164,success=False)
        self.assertEqual(p.times(200),dict(queue=4,run=8,platform=122))
        self.assertEqual(len(p.rates.similar('upload','mixed',12,120)),10)

    def test_summary_uses_original_batch_not_current_filter(self):
        bound=[dict(state='BOUND',head={'warehouse':'山东仓' if i<6 else '河北仓'},
                    purchase_observation={'taskId':'T'+str(i),'confirmedImportRequests':1}) for i in range(11)]
        last=dict(state='RUNNING',head={'warehouse':'河北仓'})
        job=dict(id='G',kind='upload',items=bound+[last],state='RUNNING')
        p=Pulse(20,'upload')
        before=ax_facts(job)
        self.assertEqual(before['groups']['正在办理，尚无发送凭据'],1)
        last['purchase_observation']=dict(state='VERIFYING',taskId='T11',confirmedImportRequests=1)
        first=ax_facts(job)
        self.assertEqual(first['groups'],{'已关联采购':11,'正在核对':1})
        self.assertEqual(first['by_wh']['河北仓']['已关联采购'],5)
        self.assertEqual(first['by_wh']['山东仓']['已关联采购'],6)
        accept_job(p,first,25)
        count_local(p,12,12,29)
        accept_job(p,ax_facts(job),30)
        self.assertEqual(p.advanced_at,25)
        self.assertIn('11/12',p.count_text())
        self.assertEqual((p.current,p.total),(11,12))
        last['state']='BOUND'
        accept_job(p,ax_facts(job),31)
        self.assertEqual(p.current,12)
        self.assertEqual(p.advanced_at,31)

    def test_allocation_counts_only_owned_commit_records(self):
        plans=[dict(operation=x,rows=[{},{}],head={'warehouse':wh})
               for x,wh in zip('abc',['山东仓','河北仓','河北仓'])]
        f=allocation_facts({'plans':plans},['a','a','c','not-in-batch'])
        self.assertEqual((f['total'],f['done'],f['rows']),(3,2,6))
        self.assertEqual(f['scope']['河北仓'],{'已保存':1,'未保存':1})

    def test_diagnostics_allowed_fields_and_prior_session_only(self):
        raw=dict(at=1999,session='abcdefabcdef',kind='work.timing',stage='upload',
                 pool='mixed',total=12,rows=120,seconds=24,secret='not-exportable')
        self.assertNotIn('secret',performance_log.clean_record(raw))
        h=Rates()
        with TemporaryDirectory() as d,patch('work_progress.LOCAL_RATES',h),patch('time.time',return_value=2000):
            path=Path(d)/'perf-v1-1-2-abcdefabcdef-1.jsonl'
            path.write_text('\n'.join(json.dumps(r) for r in [
                raw,dict(raw,at=2001),dict(raw,session='123456123456'),dict(raw,current=11),
                dict(raw,rows=-1),dict(raw,stage='not_a_stage'),dict(raw,at=-86000)])+'\n{"work.timing":',
                encoding='utf8')
            performance_log.restore_rates(d,'123456123456')
            self.assertEqual(h.similar('upload','mixed',12,120),[2.0])

    def test_instrumentation_cannot_turn_a_committed_action_into_a_retry(self):
        calls=[]
        with listening(calls.append):
            report('sent')
            with self.assertLogs(level='ERROR'),listening(lambda _:1/0):
                report('committed')
            report('ack')
        report('unrelated')
        self.assertEqual(calls,[{'kind':'sent'},{'kind':'ack'}])


if __name__=='__main__':
    unittest.main()
