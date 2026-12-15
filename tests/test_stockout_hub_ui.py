"""Real Qt navigation and spawned workers on isolated empty settings."""
import os,sys,tempfile,time,unittest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from PySide6.QtWidgets import QApplication,QMainWindow,QWidget,QVBoxLayout,QHBoxLayout,QStackedWidget
from PySide6.QtTest import QTest


class HubUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def test_switch_hides_previous_before_event_loop_and_keeps_only_own_conditions(self):
        from unittest.mock import patch
        from joined_filter import Group,Rule
        from stockout_hub import install
        from stockout_entry import Entry
        with tempfile.TemporaryDirectory() as temp, patch.object(Entry,'start'):
            host=QMainWindow();host.repository=SimpleNamespace(folder=Path(temp));host.worker=None;host.closing=False
            center=QWidget();host.setCentralWidget(center);v=QVBoxLayout(center);nav=QHBoxLayout();v.addLayout(nav)
            host.sections=QStackedWidget();host.sections.addWidget(QWidget());v.addWidget(host.sections)
            host.show_section=host.sections.setCurrentIndex
            install(host);hub=host.stockout_hub
            host.resize(1366,800);host.show()
            try:
                host.stockout.enter()
                self.app.processEvents()
                tree=Group((Rule('sku','in',('001','003')),))
                old=host.stockout.page
                self.assertTrue(old.isVisible())
                old.joined.apply(tree);old.joined.accept(None)
                old.tabs.setCurrentIndex(2)
                hub.page.tabs.setCurrentIndex(1)
                # No wait, redraw or deferred delete. A switch has to hide the old page now.
                self.assertTrue(old.isHidden())
                self.app.processEvents()
                wh=host.warehouse_stockout.page
                self.assertTrue(wh.isVisible())
                self.assertFalse(wh.joined.plan)
                self.assertFalse(any(box.isVisible() for box in wh.warehouses.values()))
                self.assertFalse(wh.pause.isVisible())
                wh.search.setText('同仓 匹配');wh.search_mode.setCurrentIndex(1)
                wh.mode.setCurrentIndex(2)
                other=Group((Rule('supplier_code','in',('S1',)),))
                wh.joined.apply(other);wh.joined.accept(None)
                draft=Group((Rule('stock','le',('4',)),))
                wh.joined.open_tree()
                self.assertIs(wh.joined.panel.parentWidget(),hub.page)
                wh.joined.panel.tree=draft
                wh.joined.panel.fold_editor()
                hub.page.tabs.setCurrentIndex(0)
                self.assertTrue(wh.isHidden())
                self.app.processEvents()
                store=host.stockout.page
                self.assertEqual(store.tabs.currentIndex(),2)
                self.assertEqual(store.joined.plan.tree,tree)
                store.joined.accept(None)
                store.joined.apply(Group((Rule('stock','le',('0',)),))) # still pending
                hub.page.tabs.setCurrentIndex(1)
                self.assertTrue(store.isHidden())
                self.app.processEvents()
                wh=host.warehouse_stockout.page
                self.assertEqual(wh.search.text(),'同仓 匹配')
                self.assertEqual(wh.search_mode.currentIndex(),1)
                self.assertEqual(wh.mode.currentIndex(),2)
                self.assertEqual(wh.joined.plan.tree,other)
                self.assertEqual(wh.joined.session.draft,draft)
                wh.joined.open_tree()
                self.assertEqual(wh.joined.panel.tree,draft)
                editor=wh.joined.panel
                hub.page.tabs.setCurrentIndex(0)
                self.assertTrue(editor.isHidden())
                self.assertEqual(host.stockout.page.joined.plan.tree,tree)
                self.assertEqual(hub.page.body.count(),1)
            finally:
                host.close();host.deleteLater();self.app.processEvents()

    def test_one_navigation_lazy_subpages_and_safe_switch(self):
        from stockout_hub import install
        with tempfile.TemporaryDirectory() as temp:
            host=QMainWindow();host.repository=SimpleNamespace(folder=Path(temp));host.worker=None;host.closing=False
            center=QWidget();host.setCentralWidget(center);v=QVBoxLayout(center);nav=QHBoxLayout();v.addLayout(nav)
            host.sections=QStackedWidget();host.sections.addWidget(QWidget());v.addWidget(host.sections);host.show_section=host.sections.setCurrentIndex
            install(host);hub=host.stockout_hub
            self.assertEqual(nav.count(),1);self.assertEqual(hub.nav.text(),'缺货率');self.assertIsNone(hub.page)
            self.assertFalse((Path(temp)/'analysis').exists())
            host.warehouse_stockout.enter()
            def wait():
                end=time.monotonic()+25
                while any(e.worker or e.queued for e in [hub,*hub.children.values()]) and time.monotonic()<end:QTest.qWait(10)
                self.assertFalse(any(e.worker or e.queued for e in [hub,*hub.children.values()]),hub.message)
            wait();self.assertIsNotNone(host.warehouse_stockout.page);self.assertIsNone(host.stockout.page)
            import threading
            event=threading.Event();host.warehouse_stockout.worker=SimpleNamespace(cancel=event,cancel_reason='')
            hub.page.controls();self.assertTrue(hub.page.stop.isEnabled());hub.page.stop.click();self.assertTrue(event.is_set())
            host.warehouse_stockout.worker=None;hub.page.controls()
            self.assertFalse((Path(temp)/'analysis/stockout/stockout.sqlite3').exists())
            hub.page.tabs.setCurrentIndex(0);wait();self.assertIsNotNone(host.stockout.page);self.assertIsNone(host.warehouse_stockout.page)
            host.sections.setCurrentIndex(0);QTest.qWait(30);wait();self.assertIsNone(hub.page);self.assertTrue(hub.prepare_close())
            host.deleteLater();self.app.processEvents()


if __name__=='__main__':unittest.main()
