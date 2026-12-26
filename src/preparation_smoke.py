"""Drive the real preparation controls on a validated local synthetic Walk only."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton
from daily_continuity_smoke import visible,require


def watch(w,view):
    table=view.table
    model=table.model()
    w.shot(view,'本地资料')
    total=model.rowCount()
    require(total==w.sample['stores'],('经营资料范围',total))
    w.press(visible(view,'勾选筛选内'))
    require(len(view.chosen())==total,'可见勾选范围')
    if total>1:
        QTest.keyClicks(view.query,'QA87001')
        require(model.rowCount()==1 and len(view.chosen())==1,'筛选外范围保护')
        w.shot(view,'筛选外保护')
        QTest.keyClick(view.query,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(view.query,Qt.Key.Key_Backspace)
        require(model.rowCount()==total and len(view.chosen())==total,'清除后恢复勾选')
    w.press(visible(view,'刷新列表'))
    require(len(view.chosen())==total,'本地刷新不丢勾选')
    w.shot(view,'核对资料与范围')
    w.mark('经营资料预览',states=[(r['scope'],r['state'],r['command'],r['task']) for r in view.rows],
           text=view.title.text(),next=view.scope_note.text(),summary=view.warehouse.text())
    w.press(view.take,decision=True)
