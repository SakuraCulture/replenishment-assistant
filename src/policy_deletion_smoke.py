"""Windows acceptance for deleting one policy from the normal policy list."""
import json
from pathlib import Path
import sys
import traceback

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from joint_export_smoke import isolated, press, write
import special_plans as plans
import special_schedule as schedules
from special_ui import Desk
from version_info import diagnostic


def exercise(app, win, root):
    expected = json.loads((root/'expected.json').read_text('utf-8'))
    path = win.work_repository.path

    press(win, '政策订单')
    desk, = [window for window in win.findChildren(Desk) if window.isVisible()]
    assert desk.tabs.currentWidget() is desk.policy_list_page
    assert desk.policy_list.rowCount() == 2
    # The selected table row differs from the current combo choice.
    assert desk.plans.currentData() == expected['other']
    row = next(i for i in range(desk.policy_list.rowCount())
               if desk.policy_list.item(i, 0).text() == '旧政策 · V1')
    desk.policy_list.selectRow(row)
    assert desk.policy_delete_button.isEnabled()
    assert desk.grab().save(str(root/'01-政策删除入口.png'))

    def decide(answer, screenshot=None):
        seen = []
        def respond():
            box = app.activeModalWidget()
            if (not isinstance(box, QMessageBox) or box.windowTitle() != '确认删除政策'):
                if box is not None:
                    box.reject()
                return
            seen.append((box.text(), box.standardButton(box.defaultButton())))
            if screenshot:
                box.grab().save(str(root/screenshot))
            QTest.mouseClick(box.button(answer), Qt.MouseButton.LeftButton)
        QTimer.singleShot(120, respond)
        press(desk, '删除所选政策')
        assert len(seen) == 1 and '旧政策 · V1' in seen[0][0] and expected['delete'][:12] in seen[0][0], seen
        assert seen[0][1] == QMessageBox.StandardButton.No

    decide(QMessageBox.StandardButton.No, '02-删除确认.png')
    assert desk.policy_list.rowCount() == 2
    assert plans.all_plans(path, 'policy', deleted=True) == []

    decide(QMessageBox.StandardButton.Yes)
    assert desk.policy_list.rowCount() == 1 and desk.plans.currentData() == expected['other']
    assert '已删除政策「旧政策」' in desk.status.text()
    assert schedules.records(path, expected['delete'])[0][2] == '已取消'

    QTest.mouseClick(desk.show_deleted, Qt.MouseButton.LeftButton)
    assert desk.policy_list.rowCount() == 1 and desk.plans.currentData() == expected['delete']
    assert not desk.policy_delete_button.isEnabled() and not desk.revise_button.isEnabled()
    assert not desk.claim_button.isEnabled() and not desk.schedule_button.isEnabled()
    assert desk.grab().save(str(root/'03-历史政策.png'))
    press(desk, '查看轮次与单据')
    assert desk.tabs.currentIndex() == 1 and desk.orders.rowCount() == 1
    assert desk.orders.item(0, 2).text() == expected['number']
    assert desk.grab().save(str(root/'04-原仓单仍可查.png'))
    desk.close()
    press(win, '政策订单')
    reopened, = [window for window in win.findChildren(Desk) if window.isVisible()]
    assert reopened.policy_list.rowCount() == 1 and reopened.plans.currentData() == expected['other']
    reopened.close()
    return {'取消确认': '保留两条原政策', '删除范围': '只删除表格所选政策',
            '定时票据': '已取消', '原仓单': expected['number'],
            '重开': '默认只显示仍在使用的政策'}


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    isolated(win,root)
    win.special_scheduler.stop()
    win.timed_workbench.timer.stop()
    app.setQuitOnLastWindowClosed(False)

    def run():
        report = dict(diagnostic(), frozen=bool(getattr(sys,'frozen',False)), passed=False)
        try:
            report.update(results=exercise(app,win,root), passed=True)
        except Exception:
            report['error'] = traceback.format_exc()
            (app.activeModalWidget() or win).grab().save(str(root/'失败现场.png'))
        finally:
            write(root/'report.json', report)
            win._discard_close = True
            win.job_dirty = False
            win.close()
            QTimer.singleShot(550, lambda: app.exit(0 if report['passed'] else 1))
    QTimer.singleShot(450, run)
