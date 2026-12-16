"""Empty business queue polls must not look like active allocation work."""
import sqlite3,sys,tempfile,unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import jst_batches,jst_tasks
from stockout_entry import Entry
from jst_task_ui import Generator


class PriorityTests(unittest.TestCase):
    def test_empty_poll_does_not_interrupt_analysis(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'isolated.sqlite3';sqlite3.connect(path).close()
            generator=SimpleNamespace(worker=object(),active_work=False,work_started=Mock(spec=['emit']))
            host=SimpleNamespace(jst_generator=generator);entry=SimpleNamespace(host=host)
            self.assertEqual(Generator.drain(generator,path,Path(temp),lambda _:None,None),[])
            generator.work_started.emit.assert_not_called()
            self.assertFalse(Entry.busy(entry));self.assertFalse(generator.active_work)

    def test_actual_allocation_work_marks_priority_before_preview(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'isolated.sqlite3'
            with closing(sqlite3.connect(path)) as db,db:
                jst_batches.schema(db);db.execute("INSERT INTO jst_batches(batch_id,status,epoch) VALUES('batch','active',0)")
                db.execute("INSERT INTO jst_batch_members(batch_id,position,oid,warehouse,status) VALUES('batch',0,'test','河北仓','pending')")
            generator=SimpleNamespace(worker=object(),active_work=False,work_started=Mock(spec=['emit']))
            entry=SimpleNamespace(host=SimpleNamespace(jst_generator=generator));seen=[]
            generator.work_started.emit.side_effect=lambda:seen.append(('started',Entry.busy(entry)))
            # The background path now reopens the signed allocation plan, never a fresh preview.
            plan={'original':'batch','payload':{'plans':[{'oid':'test','warehouse':'河北仓'}]}}
            def preview(*a,**k):
                seen.append(('preview',Entry.busy(entry)));return plan,True,[]
            with patch.object(jst_batches.confirmation,'read_authorized',side_effect=preview) as authorized,patch.object(
                    jst_batches,'preview_existing',side_effect=AssertionError('不得重新预览')),patch.object(
                    jst_batches.confirmation,'follow_up') as follow,patch.object(
                    jst_batches,'_execute_claimed',return_value={'batch_id':'batch'}) as dispatch:
                result=Generator.drain(generator,path,Path(temp),lambda _:None,None)
            self.assertEqual(result,[{'batch_id':'batch'}])
            authorized.assert_called_once_with(path,'batch',None)
            self.assertIs(dispatch.call_args.args[1],plan)
            follow.assert_called_once_with(path,{'batch_id':'batch'})
            generator.work_started.emit.assert_called_once_with()
            dispatch.assert_called_once()
            self.assertTrue(dispatch.call_args.kwargs['background'])
            self.assertEqual(seen,[('started',True),('preview',True)])

    def test_other_business_workers_still_take_priority(self):
        generator=SimpleNamespace(worker=object(),active_work=False)
        entry=SimpleNamespace(host=SimpleNamespace(jst_generator=generator,worker=object()))
        self.assertTrue(Entry.busy(entry))
        entry.host.worker=None;generator.active_work=True
        self.assertTrue(Entry.busy(entry))


if __name__=='__main__':unittest.main()
