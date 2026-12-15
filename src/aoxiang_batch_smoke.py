"""Local-only modal interaction checks, invoked exclusively by the offline EXE smoke."""
from contextlib import nullcontext, closing
import json
import sqlite3
from types import SimpleNamespace

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox
from aoxiang_batch_confirm import BatchConfirmation


def respond(trigger, inspect, *, allow=False, escape=False):
    seen, errors = [], []
    timer = QTimer()
    timer.setInterval(35)

    def visit():
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            timer.stop()
            errors.append(box.text())
            box.reject()
        if not isinstance(box, BatchConfirmation):
            return
        timer.stop()
        try:
            assert box.cancel_btn.isDefault() and not box.action_btn.isDefault()
            seen.append(inspect(box))
            if escape:
                QTest.keyClick(box.table, Qt.Key.Key_Escape)
            else:
                btn = box.action_btn if allow else box.cancel_btn
                assert btn.isEnabled() and btn.isVisible()
                QTest.mouseClick(btn, Qt.MouseButton.LeftButton)
            assert not box.isVisible()
        except BaseException:
            import traceback
            errors.append(traceback.format_exc())
            box.reject()

    timer.timeout.connect(visit)
    timer.start()
    try:
        trigger()
    finally:
        timer.stop()
    assert seen and not errors, errors or '未见批量确认框'
    return seen[0]


def exercise(win, root, fixture, report):
    from aoxiang_workflows import Workflows
    from aoxiang_workflow_ui import Manager, QueueDialog
    data = root/'batches/settings'
    store = Workflows(data/'aoxiang', business_path=data/'workbench.sqlite3')
    batch = fixture['batch']
    original = store.get(batch)
    keys = fixture['keys']
    states = fixture['states']
    enqueued = []
    # This manager owns only the isolated scope queue. No dispatcher, account or browser.
    refreshes = []
    class IsolatedManager(SimpleNamespace):
        retire_upload = Manager.retire_upload

    manager = IsolatedManager(live_uploads={batch:object(), 'other-qa-batch':object()},
                              purchase_links_changed=SimpleNamespace(emit=lambda:refreshes.append(batch)),
                              store=store, host=SimpleNamespace(work_repository=SimpleNamespace(path=store.business_path)),
                              worker=None, queue_reader=None, message='隔离验收', ensure_owner=lambda **kw:None,
                              maintenance=nullcontext, retry_queue=lambda:enqueued.append(True))
    layout = report['batch_windows'] = []
    dlg = QueueDialog(win, manager, batch)
    dlg.show()
    QTest.qWait(40)

    def select(indices):
        dlg.clear_checks_btn.click()
        for n in indices:
            dlg.table.item(n,0).setCheckState(Qt.CheckState.Checked)
        assert dlg.checked_rows()==list(indices)

    def inspect(box, indices, tag, *, simple=False):
        table = box.table
        assert table.rowCount()==len(indices)
        actual = [table.item(n, 2 if simple else 4).text() for n in range(table.rowCount())]
        assert actual==[keys[n] for n in indices], actual
        if not simple:
            decisions = [table.item(n,2).text() for n in range(table.rowCount())]
            assert decisions == [states[n] for n in indices], decisions
            count = decisions.count('可更新')
            assert box.action_btn.text()==f'更新可处理的 {count} 张'
            assert box.action_btn.isEnabled()==bool(count)
        frame = box.frameGeometry()
        area = box.screen().availableGeometry()
        assert area.contains(frame) and frame.height() <= area.height()*.8, (area,frame)
        assert table.viewport().height() >= table.rowHeight(0), (table.geometry(),frame)
        buttons = [box.cancel_btn,box.action_btn]
        positions = [b.mapToGlobal(b.rect().center()).toTuple() for b in buttons]
        for b in buttons:
            assert b.isVisible() and box.rect().contains(b.geometry()) and box.childAt(b.geometry().center())==b
        if tag:
            assert box.grab().save(str(root/(tag+'.png')))
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        QTest.qWait(40)
        assert table.currentRow()==len(indices)-1 and actual[-1] in box.detail.toPlainText()
        assert table.rowViewportPosition(table.currentRow()) in range(table.viewport().height())
        assert [b.mapToGlobal(b.rect().center()).toTuple() for b in buttons]==positions
        if tag and len(indices)>1:
            assert box.grab().save(str(root/(tag+'-末行.png')))
        layout.append(dict(title=box.windowTitle(), summary=box.summary.text(), action=box.action_btn.text(),
                           rows=len(indices),screen=area.getRect(),scale=box.devicePixelRatioF(),frame=frame.getRect(),
                           button_centers=positions, last_number=actual[-1],scroll_max=table.verticalScrollBar().maximum(),
                           buttons_fixed=True, screenshot=tag+'.png' if tag else None))
        return frame.size().toTuple()

    try:
        assert dlg.table.item(0,4).text()=='模板已变化，未上传'
        assert dlg.table.cellWidget(0,8).text()=='更新本单预览'
        assert dlg.table.cellWidget(2,8).text()=='继续核对采购结果'
        assert '模板已变化' in dlg.summary.text()
        assert dlg.grab().save(str(root/'10-混合原批次.png'))
        sizes = []
        for index, count in enumerate((1,12,36,60,60,60,12)):
            select(range(count))
            tag = ('11-范围'+str(count)) if index<4 else None
            sizes.append(respond(dlg.rebuild_btn.click,lambda b:inspect(b,range(count),tag),escape=index%2==0))
            assert dlg.checked_rows()==list(range(count)) and store.get(batch)==original and not enqueued
        assert len(set(sizes[1:]))==1
        select(range(60))
        respond(dlg.table.cellWidget(0,8).click,lambda b:inspect(b,[0],'12-单行独立更新'),escape=True)
        assert dlg.checked_rows()==list(range(60)) and store.get(batch)==original
        assert dlg.selected_btn.isEnabled()
        respond(dlg.selected_btn.trigger,lambda b:inspect(b,range(60),'13-仅执行勾选项',simple=True),escape=True)
        assert not dlg.delete_local_btn.isEnabled()
        select([1,2,4,5])
        respond(dlg.rebuild_btn.click,lambda b:inspect(b,[1,2,4,5],'15-全部保留'))
        assert store.get(batch)==original and not enqueued
        select(range(6))
        dlg.table.setRowHidden(3,True)
        respond(dlg.rebuild_btn.click,lambda b:inspect(b,[0,1,2,4,5],'16-筛选外保留'),escape=True)
        dlg.table.setRowHidden(3,False)
        assert dlg.checked_rows()==list(range(6))
        def change_selection(box):
            dlg.table.item(0,0).setCheckState(Qt.CheckState.Unchecked)
        respond(dlg.rebuild_btn.click,change_selection,allow=True)
        assert not enqueued and store.get(batch)==original and '范围已变化' in dlg.note.text(),dlg.note.text()
        select([0])
        component = store.folder/'component-state/state.sqlite'
        with closing(sqlite3.connect(component)) as db:
            old = db.execute('SELECT payload FROM purchase_creates WHERE id=?',('QA-LOCAL-000',)).fetchone()[0]
            def later(box):
                record = json.loads(old)
                record.update(state='ACCEPTED',receipt={'taskId':'SYN-LATE'},uploadAttempted=True)
                with db:db.execute('UPDATE purchase_creates SET payload=? WHERE id=?',(json.dumps(record),'QA-LOCAL-000'))
            respond(dlg.rebuild_btn.click,later,allow=True)
            assert not enqueued and store.get(batch)==original and '依据已变化' in dlg.note.text(),dlg.note.text()
            report['late_receipt_guard']=dlg.note.text()
            with db:db.execute('UPDATE purchase_creates SET payload=? WHERE id=?',(old,'QA-LOCAL-000'))
        assert not refreshes and batch in manager.live_uploads
        select(range(36))
        respond(dlg.rebuild_btn.click,lambda b:inspect(b,range(36),'17-确认12张'),allow=True)
        assert dlg.id!=batch and len(enqueued)==1,dlg.note.text()
        assert refreshes==[batch] and set(manager.live_uploads)=={'other-qa-batch'}
        report['retired_display']={'batch':batch,'refreshes':len(refreshes),'other_kept':True}
        new = store.get(dlg.id)
        after = store.get(batch)
        wanted = [k for n,k in enumerate(keys[:36]) if states[n]=='可更新']
        assert len(wanted)==12 and new['kind']=='prepare' and [i['key'] for i in new['items']]==wanted
        audit = []
        for n,(a,b) in enumerate(zip(original['items'],after['items'],strict=True)):
            if a['key'] in wanted:
                assert b['state']=='SKIPPED' and b['rebuild_to']==new['id']
                assert a['summary']==b['summary']
            else:
                assert a==b,a['key']
            audit.append(dict(number=a['key'],warehouse=a['head']['warehouse'],selected=n<36,
                              decision=states[n] if n<36 else '未选',before=a['state'],after=b['state'],
                              unchanged=a==b, successor=b.get('rebuild_to'),quantity=a['summary']['quantity'],
                              amount=a['summary']['amount']))
        report['mixed_scope']=dict(original=batch,successor=new['id'],updated=wanted,items=audit,
                                   queued=len(enqueued), dispatch_enabled=False)
        assert dlg.grab().save(str(root/'18-仅可更新项进入后继.png'))
        select(range(12))
        for action,tag in ((dlg.end_local_btn,'19-结束本地准备'),(dlg.delete_local_btn,'20-删除本地准备')):
            assert action.isEnabled()
            respond(action.trigger,lambda b:inspect(b,[keys.index(k) for k in wanted],tag,simple=True),escape=True)
            assert store.get(new['id'])==new and len(enqueued)==1
        report['checks'].extend(['1/12/36/60 张首行和末行可达，连续开关、取消、Esc 不改变原单，两个按钮固定',
             '单行入口独立，隐藏行不执行，全待核禁止更新，确认中更换勾选或迟到回执均阻止办理',
             '36 张选中仅 12 张进入新本地队列，另 24 张和未选 24 张逐字段保持，三处相邻确认可滚动退出'])
    finally:
        dlg.close()
        dlg.deleteLater()
