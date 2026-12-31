"""Desktop actions on the synthetic continuity profile. No platform calls."""
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit, QMessageBox
from daily_continuity_smoke import require, visible
from reuse_ui_smoke import modal, press


def fallback(a, enable):
    """Exercise the actual maintenance controls under the preparation entry."""
    from operating_data.compatibility import status
    from operating_data.store import Center
    from prep_policy import read
    center=Center.optional(a.path.parent)
    require(center and status(center)[0] is not enable,'请从相反状态的合成副本开始')
    prep=read(a.path)
    title='进入兼容模式' if enable else '退出兼容模式'
    def accept(view):
        actor,reason=view.findChildren(QLineEdit)
        QTest.keyClicks(actor,'qa128')
        QTest.keyClicks(reason,'offline-handover')
        a.shot(view,'切换前说明')
        press(a,view,'确认'+title,True)
    def change(desk):
        modal(a,lambda:press(a,desk,title),accept,lambda d:d.windowTitle()==title)
        a.mark('开关已留痕',status(center)[0] is enable and '已'+title in desk.note.text(),
               note=desk.note.text(),state=status(center))
        a.shot(desk,'切换后保留记录')
        press(a,desk,'关闭')
    def overview(view):
        modal(a,lambda:press(a,view,'资料设置与回补'),change,
              lambda d:d.windowTitle()=='统一经营数据中心')
        a.shot(view,'重新判断')
        a.mark('不动准备开关和业务结果',prep==read(a.path) and not a.win.results,
               prep=prep,rows=view.rows)
        press(a,view,'返回')
    modal(a,lambda:press(a,a.win,'经营资料复用'),overview,
          lambda d:d.objectName()=='reusableSources')


def verify_before_compute(a,show):
    from operating_data.scope import frozen_reports
    from preparation_smoke import lanes
    from PySide6.QtCore import QTimer
    h=a.win
    require(a.sample['stores']==2 and a.spec.get('manual_probe')==2,'合成双店')
    show(True)
    a.wait(lambda:h.loaded and not h.worker and visible(h,'获取资料并计算'),'取得原批')
    proof=frozen_reports(h.loaded)
    lanes(a)
    flag=a.root/'before-review.ready'
    require(not flag.exists(),'只接受本轮注入')
    flag.write_text('ready',encoding='ascii')
    a.wait(lambda:(a.root/'before-review.fault').is_file(),'等待隔离资料变化',80)
    alerts=[]
    def warning():
        if end or alerts:return
        box=a.app.activeModalWidget()
        if not isinstance(box,QMessageBox):
            QTimer.singleShot(40,warning)
            return
        a.last_modal=box
        a.shot(box,'采用后校验')
        alerts.append(' '.join([box.text(),box.informativeText(),box.detailedText()]))
        box.reject()
    end=[]
    QTimer.singleShot(40,warning)
    try:
        a.press(visible(h,'获取资料并计算'))
        a.wait(lambda:not h.worker,'校验结束',100)
        a.pump(250)
    finally:
        end.append(True)
    from PySide6.QtCore import Qt
    a.shot(h,'未换源')
    page=h.daily_desk.execution
    notices=alerts+[h.status.text()]+[x.message for x in a.center.items[:8]]
    if page.table.isVisible():
        for row in range(page.table.model().rowCount()):
            index=page.table.model().index(row,0)
            point=page.table.visualRect(index).center()
            QTest.mouseClick(page.table.viewport(),Qt.MouseButton.LeftButton,pos=point)
            a.pump(80)
            notices.append(page.detail_text.text())
            a.shot(h,'原任务失败原因'+str(row+1))
    a.mark('校验失败后不换源不重算',not h.results and (not h.loaded or frozen_reports(h.loaded)==proof)
           and any(any(k in line for k in ('分区','原件','门店目录','门店映射','门店与平台','许可已变化'))
                   for line in notices),notices=notices,refs=proof)
