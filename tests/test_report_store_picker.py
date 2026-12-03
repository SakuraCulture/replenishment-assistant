"""Selection stays keyed by store code across search, cancel and all-store modes."""
import os
import unittest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from timed_workbench_ui import ReportStorePicker

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


class ReportStorePickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        self.picker = ReportStorePicker(parent, {'0007':'同名便利店', 'AX-02':'同名便利店', 'B09':'河东店'},
                                        ['LEGACY-01'])
        self.addCleanup(self.picker.deleteLater)
        self.picker.show()

    def test_names_and_codes_can_be_searched_without_losing_hidden_selection(self):
        p = self.picker
        p.search.setText('同名便利店')
        self.assertEqual(sum(not item.isHidden() for item in p.items), 2)
        QTest.mouseClick(p.select_filtered, Qt.MouseButton.LeftButton)
        self.assertEqual(set(p.checked()), {'LEGACY-01','0007','AX-02'})
        p.search.setText('ａｘ－０２')
        visible = [item for item in p.items if not item.isHidden()]
        self.assertEqual([item.data(Qt.ItemDataRole.UserRole) for item in visible], ['AX-02'])
        p.listing.setCurrentItem(visible[0])
        QTest.keyClick(p.listing, Qt.Key.Key_Space)
        self.assertEqual(set(p.checked()), {'LEGACY-01','0007'})
        QTest.mouseClick(p.apply, Qt.MouseButton.LeftButton)
        self.assertEqual((p.result(), p.codes), (QDialog.DialogCode.Accepted, ['LEGACY-01','0007']))

    def test_clearing_selected_stores_needs_an_explicit_all_store_choice(self):
        p = self.picker
        p.search.setText('河东')
        QTest.mouseClick(p.clear_selection, Qt.MouseButton.LeftButton)
        self.assertEqual(p.checked(), [])
        self.assertFalse(p.apply.isEnabled())
        p.use_checked()
        self.assertEqual(p.result(), QDialog.DialogCode.Rejected)
        p.use_all()
        self.assertEqual((p.result(), p.codes), (QDialog.DialogCode.Accepted, []))
