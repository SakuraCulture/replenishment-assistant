"""Check elapsed-time budgets independently of the browser's virtual time."""
from threading import Event
import unittest
from unittest.mock import Mock,patch
import stockout_acquisition as ac


class Deadlines(unittest.TestCase):
    def run_clock(self,sample,step=1,cancel=None):
        elapsed=0
        self.events=[]
        client=Mock()
        self.client=client
        def sleep(_):
            nonlocal elapsed
            elapsed+=step
            self.elapsed=elapsed
            if elapsed>11000:raise AssertionError('unbounded')
        def status(*_):
            state,items=sample(elapsed)
            if client.request.called:state='PAUSED'
            return dict(state=state,record=dict(items=items),sequence=int(elapsed))
        with patch.object(ac,'time',monotonic=lambda:elapsed,sleep=sleep),patch.object(ac,'refresh_job',status):
            return ac._wait_for_export(None,client,'cid',88,cancel or Event(),self.events.append)

    def test_steady_progress_beyond_old_hour(self):
        for seconds in (42.44,4.38):
            def sample(t):
                done=min(88,round(t/seconds))
                return ('SUCCEEDED' if done==88 else 'RUNNING',
                        [dict(state='SUCCEEDED',task_id=str(i)) for i in range(done)]+
                        [dict(state='PENDING') for _ in range(88-done)])
            job,_=self.run_clock(sample,seconds)
            self.assertEqual(job['state'],'SUCCEEDED')
            self.assertAlmostEqual(self.elapsed,88*seconds)
            self.client.request.assert_not_called()

    def test_repeated_heartbeat_does_not_buy_time(self):
        with self.assertRaisesRegex(ac.ExportTimeout,'15 分钟'):
            self.run_clock(lambda t:('RUNNING',[dict(state='RUNNING',task_id='accepted',phase='WAIT_TASK')]))
        self.assertEqual(self.elapsed,901)
        self.client.request.assert_called_once_with('pause',command_id='cid')

    def test_stuck_before_submit(self):
        with self.assertRaisesRegex(ac.ExportTimeout,'5 分钟'):
            self.run_clock(lambda t:('RUNNING',[dict(state='RUNNING',phase='RUNNING')]))
        self.assertEqual(self.elapsed,301)

    def test_absolute_cap(self):
        def sample(t):
            return 'RUNNING',[dict(task_id=str(i),state='RUNNING',phase='WAIT_TASK') for i in range(t//180+1)]
        with self.assertRaisesRegex(ac.ExportTimeout,'整批安全时限'):
            self.run_clock(sample)
        self.assertEqual(self.elapsed,10801)

    def test_pause_inflight_receipt(self):
        stop=Event()
        def sample(t):
            stop.set()
            return 'RUNNING',[dict(state='RUNNING',task_id='id',phase='WAIT_TASK')]*(84 if t else 83)+[dict(state='PENDING')]*4
        with self.assertRaisesRegex(ac.Cancelled,'已受理 84 家.*已取件 0/88 家.*未提交 4 家'):
            self.run_clock(sample,5,stop)
        self.client.request.assert_called_once_with('pause',command_id='cid')
