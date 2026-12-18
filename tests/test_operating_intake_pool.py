from dataclasses import replace
from threading import Event
from unittest.mock import Mock,patch
import shutil

from aoxiang_acquisition import manifest
from operating_data import intake_pool as intake
from operating_data.audit import ReviewRequired
from runtime_support import Cancelled
from test_operating_store import Fixture,event,sample
import test_operating_bridge


class Batch(Fixture):
    def setUp(self):
        super().setUp()
        self.entries=[]
        for i in range(2):
            code=str(i+1).zfill(4)
            sample(self.p,code=code)
            a=replace(self.a,scope=code)
            v=event(self.p,'batch-'+code,access=a)
            target=self.root/'aoxiang/component-state/command-files'/v.operation/('0-'+v.source_sha+'.xlsx')
            target.parent.mkdir(parents=True)
            shutil.copyfile(self.p,target)
            self.c.configure(a,{'capture':True,'scheduled':True},actor='qa',reason='batch')
            self.c.register(v)
            self.entries.append((v,target))

    def test_real_processes_and_duplicate_callbacks(self):
        for _ in range(2):
            with patch.object(intake,'lanes',return_value=2):
                intake.dispatch(self.c,self.entries,'scheduled',None,lambda x:None)
        self.assertEqual(2,self.counts()['dataset'])
        self.assertEqual(2,self.counts()['operation'])
        for v,_ in self.entries:
            self.assertEqual(6,self.c.verify(self.c.reference(v),v.access)['rows'])

    def test_deny_before_process_and_release_memory(self):
        stop=Event()
        before=intake.shared.reserved()
        with patch.object(intake,'_launch') as start,patch.object(intake,'lanes',return_value=2), \
                patch.object(intake.shared,'acquire',return_value='提交余量不足'):
            self.assertRaises(Cancelled,intake.dispatch,self.c,self.entries,'scheduled',stop,lambda msg:stop.set())
            start.assert_not_called()
        self.assertEqual(before,intake.shared.reserved())
        self.assertFalse(self.c.history(self.a))

    def test_dead_child_requires_the_original_proof_never_a_resubmit(self):
        event,path=self.entries[0]
        process=Mock(exitcode=73)
        pipe=Mock()
        pipe.recv.side_effect=EOFError()
        def lost():
            intake._finish(self.c,'scheduled',{42:(process,pipe,object(),event)},42)
        with patch.object(self.c,'capture') as retry:
            self.assertRaises(ReviewRequired,lost)
            retry.assert_not_called()
        self.c.capture(event,path)
        with patch.object(self.c,'capture') as retry:
            lost()
            retry.assert_not_called()
        process.join.assert_called()

    def test_untrusted_transport_cannot_supply_a_local_version(self):
        self.v=event(self.p,access=self.entries[-1][0].access)
        jobs,cid,record,v,path=test_operating_bridge.Observer._insert(self)
        record['items'][0]['result']['operating']={'mode':'active','ref':{'dataset':'forged'}}
        with patch('operating_data.bridge.observe_ax'):
            jobs.observe(cid,record)
        result=manifest(jobs.get(cid),jobs.path.parent/'component-state')
        self.assertNotIn('operating',result['files'][0])
