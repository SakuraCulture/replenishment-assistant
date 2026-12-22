"""Offline concurrency rehearsal with real workbench and work-io child processes."""
from __future__ import annotations

import os
import time
from pathlib import Path
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QPixmap, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
from aoxiang_directory import atomic_json


def conflict(w, box):
    detail = box.text()+' '+box.informativeText()+' '+box.detailedText()
    w.result['conflict'] = detail
    w.mark('过期窗口提示刷新或查原签发',
           any(k in detail for k in ('已更新','重新核对','重新查看','其他窗口','刷新','重新确认','已发生变化')),
           detail=detail)
    w.press(box.button(QMessageBox.Ok))


def confirm(w, dialog):
    target = 'QA87002' if w.phase == 'reader' else 'QA87001'
    for code, _, item, _ in dialog.items:
        if code != target and item.checkState()==Qt.CheckState.Checked:
            grid = dialog.table
            grid.scrollToItem(item)
            rect = grid.visualItemRect(item)
            QTest.mouseClick(grid.viewport(),Qt.MouseButton.LeftButton,
                             pos=QPoint(rect.left()+9,rect.center().y()))
    assert set(dialog.warehouses())=={target}, dialog.warehouses()
    if dialog.preview is None:
        w.press(dialog.refresh_btn)
    w.wait(lambda:dialog.ok.isEnabled(),'更新选中仓差异',35)
    child = dialog.execute_request.args[1].process
    assert child.is_alive()
    if w.phase=='reader':
        dialog.destination.setFocus()
        QTest.keyClicks(dialog.destination,'-manual-test')
    def status():
        return dict(selection=dialog.warehouses(),typed=dialog.destination.text(),
                    store=target,source=w.win.saved_time,ready=dialog.ok.isEnabled(),
                    model=dialog.breakdown.toPlainText())
    state=status()
    w.result.update(status_before=state,worker_pid=child.pid)
    w.shot(dialog,'签发差异核对')
    atomic_json(w.root/(w.phase+'-ready.json'),dict(window=os.getpid(),worker=child.pid,
                prepare_ns=time.time_ns(),db=str(Path(w.path).resolve()),file_no=str(w.path.stat().st_ino),**state))
    if w.phase=='reader':
        w.wait(lambda:(w.root/'left-done.json').is_file() and (w.root/'right-done.json').is_file(),
               '另一店勾选与输入保持',80)
        w.shot(dialog,'保留另一店输入')
        w.result['status_after']=status()
        w.mark('另一店输入、勾选、差异与加载的版本保持',status()==state and '-manual-test' in state['typed'])
        from daily_continuity_smoke import visible
        w.press(visible(dialog,'取消'))
        return
    w.wait(lambda:(w.root/'confirm-go.json').is_file(),'两个原预览均准备后同时确认',45)
    w.result['confirm_ns']=time.time_ns()
    w.press(dialog.ok,decision=True)


class Recording:
    """Capture this isolated client area and its own modal only. No desktop pixels."""
    def __init__(self, w):
        self.w = w
        self.frames = []
        self.folder = w.root/(w.phase+'-frames')
        self.folder.mkdir()
        self.timer = QTimer(w.win)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.capture)
        self.timer.start()

    def capture(self):
        w = self.w
        if not w.win.isVisible():
            return
        image = QPixmap(1470,880)
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        window = w.app.activeModalWidget()
        try:
            painter.drawPixmap(0,0,w.win.grab())
            if window and window.isVisible():
                x = max(0,(image.width()-window.width())//2)
                y = max(0,(image.height()-window.height())//2)
                painter.drawPixmap(x,y,window.grab())
        finally:
            painter.end()
        ns=time.time_ns()
        frame = f'{len(self.frames):05}.jpg'
        if image.save(str(self.folder/frame),'JPG',84):
            self.frames.append(dict(ns=ns,file=frame,modal=window.windowTitle() if window else ''))

    def finish(self):
        self.timer.stop()
        self.capture()
        atomic_json(self.folder/'timeline.json',self.frames)


def exercise(w):
    if w.phase=='exercise':
        w.sign()
        return
    h=w.win
    w.stage='准备与签发'
    recording=Recording(w)
    try:
        w.press(w.wait(lambda:h.home_console.resume_btn if h.home_console.resume_btn.isVisible()
                       and h.home_console.resume_btn.isEnabled() else None,'从首页续作原稿',35))
        w.wait(lambda:not h.worker and h.loaded and len(h.results)==2,'恢复两店结果',45)
        if not h.daily_desk.review.sign.isVisible():
            w.press(h.nav[3])
        w.shot(h,'续作两店原结果')
        w.press(h.daily_desk.review.sign)
        if w.phase!='reader':
            w.pump(250)
            w.result['finished_ns']=time.time_ns()
            w.result['signed']=h.signing_footer.import_returns.isVisible()
            text=h.status.text()
            w.result['notice']=text
            if '本窗口未提交' in text and '刷新并查原单' in text:
                w.mark('旧窗口明确显示刷新与原门店', 'QA87001' in text,notice=text)
                w.result['conflict']=text
            w.shot(h,'确认返回工作台')
            w.mark('签发可查或明确拦截',bool(w.result.get('conflict'))!=w.result['signed'])
    finally:
        recording.finish()
        atomic_json(w.root/(w.phase+'-done.json'),dict(window=os.getpid(),time_ns=time.time_ns()))
