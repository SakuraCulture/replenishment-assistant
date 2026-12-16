"""Regression for a same-position second press at the bottom of a 21-order batch."""
import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from aoxiang_workflow_ui import QueueDialog
from ui_controls import STYLE


class QueueStub:
    def __init__(self, path):
        self.folder = path
        self.store = self
        self.worker = None
        self.message = ''
        self.lookups = []
        self.job = dict(id='upload-test', kind='upload', state='COMPLETED', created_at=1, sequence=1,
                        verification_queue=[], message='已完成\n累计已受理 21 张', items=[
            dict(item_id=f'id-{i}', key=f'BH-{i}', state='BOUND', position=i-1,
                 head=dict(store=f'S{i}', warehouse='山东仓', number=f'BH-{i}'),
                 package={'id':f'purchase-{i}'}, result={'binding':{'orderId':f'PO-{i}'}},
                 purchase_observation={'taskId':f'original-{i}', 'confirmedImportRequests':1},
                 error=None) for i in range(1,22)])

    def list(self):
        return [copy.deepcopy(self.job)]

    def ensure_owner(self):
        pass

    def tick(self):
        pass

    def queue_verification(self, batch, ids):
        self.lookups.append((batch, ids))
        self.job['verification_queue'].extend(ids)
        self.job.update(sequence=self.job['sequence']+1, state='QUEUED', message='正在核对')


class BatchStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not QApplication.instance():
            os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
            cls.app = QApplication([])
            cls.app.setStyle('Fusion')
            cls.app.setStyleSheet(STYLE)
        else:
            cls.app = QApplication.instance()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = QueueStub(Path(tmp.name))
        self.d = QueueDialog(None, self.m, self.m.job['id'])
        self.d.timer.stop()
        self.addCleanup(self.d.deleteLater)
        self.addCleanup(self.d.hide)
        self.d.resize(1160,720)
        self.d.show()
        self.t = self.d.table
        self.settle()
        self.assertEqual(self.t.rowCount(),21,self.d.note.text())
        self.t.scrollToBottom()
        h = self.t.horizontalScrollBar()
        h.setValue(h.maximum())
        self.settle()

    def settle(self):
        for _ in range(3):
            self.app.processEvents()

    def position(self, row):
        btn = self.t.cellWidget(row,8)
        return btn.mapTo(self.t.viewport(),btn.rect().center())

    def press(self,pos):
        viewport = self.t.viewport()
        widget = viewport.childAt(pos)
        self.assertIsNotNone(widget)
        QTest.mouseClick(widget,Qt.LeftButton,Qt.NoModifier,widget.mapFrom(viewport,pos))
        self.settle()

    def test_same_position_does_not_click_previous_order(self):
        self.t.item(18,0).setCheckState(Qt.Checked)
        btn = self.t.cellWidget(17,8)
        p = self.position(17)
        p.setY(p.y()-3)
        def anchor():
            return (self.position(17),self.t.viewport().mapToGlobal(self.position(17)),
                    self.t.horizontalScrollBar().value(),self.t.verticalScrollBar().value())
        original = anchor()
        self.press(p)
        self.press(p)
        self.assertEqual(self.m.lookups,[('upload-test',['id-18'])])
        self.assertEqual(anchor(),original)
        self.m.worker = SimpleNamespace(job=self.m.job)
        self.m.message = '等待原任务核实。'*100
        self.m.job.update(sequence=3,state='RUNNING')
        self.d.refresh()
        self.settle()
        self.assertEqual(anchor(),original)
        self.assertIn(self.m.message,self.d.note.text())
        self.assertGreater(self.d.note.verticalScrollBar().maximum(),0)
        self.m.worker = None
        self.m.job.update(sequence=4,state='COMPLETED_WITH_ERRORS',verification_queue=[],message='已处理')
        self.m.job['items'][15].update(state='REVIEW',error={'code':'TASK_PENDING'})
        self.d.refresh()
        self.settle()
        self.assertEqual(self.d.checked_rows(),[18])
        self.assertIs(btn,self.t.cellWidget(17,8))
        self.assertEqual(anchor(),original)
        self.press(p)
        self.assertEqual(len(self.m.lookups),1)
        self.press(self.position(18))
        self.assertEqual(self.m.lookups[-1],('upload-test',['id-19']))

    def test_disabling_clicked_button_does_not_target_the_next_order(self):
        self.d.resize(1160,840)
        self.settle()
        self.t.scrollToTop()
        h=self.t.horizontalScrollBar()
        h.setValue(max(0,h.maximum()-6))
        self.t.item(2,0).setCheckState(Qt.Checked)
        self.settle()
        for n in (1,6):
            p=self.position(n)
            p.setX(min(p.x(), self.t.viewport().width()-12))
            self.assertIs(self.t.viewport().childAt(p),self.t.cellWidget(n,8))
            offset=self.t.horizontalScrollBar().value(),self.t.verticalScrollBar().value()
            self.press(p)
            self.assertEqual(self.t.currentRow(),n)
            self.assertEqual((self.t.horizontalScrollBar().value(),self.t.verticalScrollBar().value()),offset)
            self.assertEqual(self.d.checked_rows(),[2])
            self.assertEqual(self.m.lookups[-1],('upload-test',[f'id-{n+1}']))
            self.assertIn(f'BH-{n+1}',self.d.row_hint.text())

    def test_stale_button_cannot_verify_another_batch_or_hidden_order(self):
        self.t.setRowHidden(17,True)
        self.d.verify_row('upload-test','id-18')
        self.d.verify_row('different-batch','id-19')
        self.assertFalse(self.m.lookups)
        self.t.setRowHidden(17,False)
        self.d.verify_row('upload-test','id-18')
        self.d.verify_row('upload-test','id-18')
        self.assertEqual(self.m.lookups,[('upload-test',['id-18'])])
