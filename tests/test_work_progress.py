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
    def test_scope_progress_is_bound_to_payment_revision_and_warehouse(self):
        from upload_presentation import capture, project, stamp
        def row(warehouse):
            return dict(oid='one',revision=3,digest='signed',execution_epoch=4,visibility_token=5,
                        warehouse=warehouse,number='one-'+warehouse,
                        platform_tracking={'payment_basis':[2,'paid']})
        sd,hb=row('山东仓'),row('河北仓')
        p=dict(version=2,digest='paid')
        items=[dict(head=sd,expected_payment=p,state='BOUND',result={'binding':{'orderId':'PO-SD'}}),
               dict(head=hb,expected_payment=p,state='ACCEPTED')]
        job=dict(id='upload',kind='upload',state='RUNNING',items=items,sequence=3,prepared_id='preview')
        captured=capture(job)
        key=('one','山东仓')
        line=captured.lines[key]
        self.assertTrue(line.matches(sd))
        self.assertFalse(line.matches(hb))
        for wrong in [dict(revision=5),dict(digest='stale'),dict(execution_epoch=1),
                      dict(visibility_token=0),dict(number='wrong'),dict(cancelled_payment_hold=True),
                      dict(platform_tracking={'payment_basis':[1,'paid']}),
                      dict(platform_tracking={'payment_basis':[2,'held']}),
                      dict(platform_tracking={'payment_basis':[2,'paid'],'void_numbers':['PO-SD']})]:
            self.assertFalse(line.matches({**sd,**wrong}))
        self.assertIsNone(capture(dict(job,items=items+items)))
        old=dict(human=4,system=0,external=0,purchase_review=3)
        snapshots={(h['oid'],h['warehouse']):(stamp(h),h['number'],[2,'paid'],'human',True,[]) for h in (sd,hb)}
        expected=dict(human=2,system=1,external=1,purchase_review=1)
        for _ in range(3):
            lines,adjusted=project({'upload':captured},snapshots,old)
            self.assertEqual(expected,adjusted)
            self.assertEqual(2,len(lines))
            self.assertEqual(old['human'],4)
        self.assertEqual(project({'upload':captured},{key:snapshots[key]},old)[1]['human'],3)
        self.assertEqual(project({'upload':captured,'overlap':captured},snapshots,old),([],old))

    def test_authorized_members_not_offered_again_while_metadata_is_stale(self):
        from business_decisions import ax_decisions
        heads=[dict(oid='X',revision=2,warehouse=w) for w in ('山东仓','河北仓')]
        job=dict(kind='prepare',state='READY',id='prepared',items=[
            dict(key=h['warehouse'],head=h,state='PREPARED',package={'id':i},summary={'amount':'1.50'})
            for i,h in enumerate(heads)])
        _,groups=next(ax_decisions([job],heads,just_authorized={('prepared','河北仓')}))
        self.assertEqual([r['key'] for r in groups['ready']],['山东仓'])
        self.assertEqual(str(groups['ready_amount']),'1.50')

    def test_operations_check_shows_actual_scope_without_claiming_commit(self):
        from operations_ui import review_progress
        seen=[]
        review_progress(seen.append)({'done':48,'total':60})
        self.assertEqual((seen[0].current,seen[0].total),(48,60))
        self.assertIn('已核对 48/60 张',seen[0])
        self.assertIn('剩余 12 张',seen[0])
        self.assertIn('尚未保存',seen[0])
        self.assertNotIn('{',seen[0])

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

    def test_request_status_goes_to_evidence_only_and_not_batch_label(self):
        from threading import Event
        from unittest.mock import Mock
        from aoxiang_workflow_runner import Runner
        # Even a terminal remote BOUND is not a committed local association.
        for action,terminal in (('purchase','ACCEPTED'),('purchase','BOUND'),('template','READY'),
                                ('receipt','OBSERVED'),('receipt','SYNCED'),('purchase','NEEDS_REVIEW')):
            with self.subTest(action=action,state=terminal):
                raw=[dict(state='RUNNING',stage='POLLING'),dict(state=terminal,active=False)]
                client=Mock()
                client.request.side_effect=raw
                notes=[]
                evidence=[]
                runner=Runner(None,client,'.','.',cancel=Event(),progress=notes.append,delay=0)
                last=runner.wait_status(action+'.status','id','ORIGINAL',
                                        cancel_action=action+'.pause',notify=evidence.append)
                self.assertIs(last,raw[-1])
                self.assertEqual(evidence,raw)
                self.assertTrue(notes)
                self.assertTrue(all(not text.isascii() and terminal not in text for text in notes))
                self.assertNotIn('已关联采购',''.join(notes))
                self.assertEqual(client.request.call_count,2)

    def test_unknown_single_request_code_cannot_change_batch_progress(self):
        from types import SimpleNamespace
        from work_feedback_ui import WorkStrip
        from aoxiang_workflow_runner import query_note
        self.assertEqual(query_note('receipt.status',{'stage':'正在查回原件'},True),'正在查回原件')
        item=SimpleNamespace(worker=True,pulse=Pulse(10,'upload'),message='保留原任务',ended=None)
        item.pulse.enter('run',11,'核对原采购')
        item.pulse.measure(11,12,12,label='已关联采购')
        strip=SimpleNamespace(schedule=lambda:None)
        WorkStrip.note_ax(strip,item,'FUTURE_CODE')
        self.assertEqual((item.pulse.reason,item.message),('核对原采购','保留原任务'))
        self.assertIn('11/12',item.pulse.count_text())
        self.assertEqual(item.pulse.advanced_at,12)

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
