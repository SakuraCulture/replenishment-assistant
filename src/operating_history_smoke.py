"""Offline checks using the history, frozen evidence, archive and analytics controls."""
from __future__ import annotations

from decimal import Decimal
import json
import time
import traceback

from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox,QDialog,QPlainTextEdit

from operating_center_smoke import Driver,require,validate


class Trace(Driver):
    def wait(self,condition,seconds=24):
        end=time.monotonic()+seconds
        while not condition():
            require(not self.failed,str(self.failed[-1:]))
            require(time.monotonic()<end,'等待窗口完成超时 '+str(self.advice[-1:]))
            loop=QEventLoop()
            QTimer.singleShot(30,loop.quit)
            loop.exec()

    def work(self):
        w=self.win
        require(w.work_repository.path==self.root/'settings/workbench.sqlite3','资料身份检查')
        w.browser_status.paused=True
        w.browser_status.initial.stop()
        for owner in (w.browser_status,w.jst_fulfillment_runner,w.scheduled,w.aoxiang_workflows,w.jst_generator):
            owner.timer.stop()
        w.resize(1470,900)
        spec=json.loads((self.root/'track.json').read_text('utf-8'))
        require(spec['mode']==self.mode,'场次不符')
        if spec['kind']=='analytics':
            self.analytic(spec)
        else:
            self.history(spec)

    def analytic(self,spec):
        w=self.win
        w.show_section(3)
        w.tracking_tabs.setCurrentIndex(1)
        panel=w.analytics
        panel.start.setText(spec['day'])
        panel.end.setText(spec['day'])
        self.wait(lambda:panel.worker is None)
        self.press(w,panel.query_btn)
        self.wait(lambda:panel.worker is None and panel.report is not None)
        require(len(panel.report['heads'])==2,'两张归档仓单')
        for key in ('value','skus','quantity'):
            panel.metric_choice.setCurrentIndex(panel.metric_choice.findData(key))
            self.wait(lambda:panel.worker is None and panel.funnel.item(0,3))
            text=[panel.funnel.item(0,j).text() for j in range(7)]
            self.report[key]=text
            self.shot(w,'阶段-'+key)
        value,count=spec['expected']
        label=f'待核（{count} 款）' if value=='待核' else str(value)+(f' · {count} 款待核' if count else '')
        require(text[1:5]==['48','48',label,'待核（2 款）'],text)
        panel.export_kind.setCurrentIndex(0)
        self.press(w,panel.export_btn)
        self.wait(lambda:panel.worker is None and '分析报表已导出' in panel.note.text())
        self.shot(w,'汇总导出完成')
        self.report['completion']=panel.note.text()

    def history(self,spec):
        w=self.win
        w.show_section(2)
        self.wait(lambda:not w.archive_query_pending and w.archive_table.rowCount())
        self.shot(w,'签发清单')
        expected={row['number']:row for row in spec['heads']}
        require({h['number'] for h in w.archive_orders}==set(expected),'全部历史单可见')
        self.report['observed']=[]
        for i,head in enumerate(w.archive_orders):
            frozen=expected[head['number']]
            cell=w.archive_table.cellWidget(i,w.archive_table.columnCount()-1)
            require(cell and cell.text()=='查看单据','原单详情')
            w.archive_table.scrollToItem(w.archive_table.item(i,3))
            self.modal(w,cell,lambda d:self.order(d,frozen,spec.get('prior')))
        if self.mode=='versions':
            self.preview()
        require(not self.advice,self.advice)

    def order(self,d,h,prior):
        self.wait(lambda:d.selected is not None)
        require(all(d.selected[k]==h[k] for k in ('number','day','revision','warehouse','digest')),h['number'])
        require(len(d.products)==h['n'],'明细条数')
        rows=[{k:p[k] for k in ('sku','signed','amount')} for p in d.products]
        require(sum(Decimal(str(x['amount'])) for x in rows)==Decimal(str(h['amount'])),'当时金额')
        observed=dict(day=h['day'],number=h['number'],version=h['revision'],signed=rows,materials=[])
        self.report['observed'].append(observed)
        self.tab(d,1)
        self.shot(d,'签发-'+h['warehouse'])
        def popup():
            try:
                menu=d.export_menu.menu()
                action=next(a for a in menu.actions() if a.text()=='当时经营资料')
                QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(action).center())
            except BaseException:
                self.failed.append(traceback.format_exc())
                d.export_menu.menu().close()
        def visit():
            v=self.app.activeModalWidget()
            if not v or not v.windowTitle().startswith('当时经营资料 ·'):
                return
            clock.stop()
            try:
                box=v.findChild(QComboBox)
                text=v.findChild(QPlainTextEdit)
                button=self.button(v,'查看当时原行及字段类型')
                require(box.count()==2,'本店和本仓各一项')
                for i in range(box.count()):
                    box.setCurrentIndex(i)
                    body=text.toPlainText()
                    observed['materials'].append(dict(label=box.currentText(),body=body,raw=button.isEnabled()))
                    self.shot(v,'资料-'+str(i))
                    if i==0 and prior:
                        chosen=next(r for r in prior['adopted'] if r['day']==h['day'])
                        require(prior['newer'] not in body,'没有切换新版本')
                        if self.mode=='lost' and h['day']=='2026-11-30':
                            require('待恢复' in body and not button.isEnabled(),'分区缺失，未补另一版本')
                            continue
                        require(chosen['version'] in body and chosen['sha'] in body,'当时采集摘要及版本')
                    if i==0 or self.mode=='versions':
                        require('原版本校验通过' in body and button.isEnabled(),body[:150])
                        def raw(q):
                            require(q.sheet.count() and q.model.rowCount(),'保留原列')
                            self.shot(q,'类型及原值')
                        self.modal(v,button,raw)
            except BaseException:
                self.failed.append(traceback.format_exc())
            finally:
                v.reject()
        clock=QTimer(d)
        clock.setInterval(80)
        clock.timeout.connect(visit)
        clock.start()
        QTimer.singleShot(120,popup)
        try:
            self.press(d,d.export_menu)
            self.wait(lambda:len(observed['materials'])==2)
        finally:
            clock.stop()

    def preview(self):
        from archive_batch_ui import Preview
        w=self.win
        self.press(w,'勾选本页')
        self.press(w,'展开辅助导出与维护')
        events=[]
        def dispatch():
            v=self.app.activeModalWidget()
            try:
                if isinstance(v,Preview) and not events:
                    self.shot(v,'原版资料核对')
                    require(v.start.isEnabled() and len(v.plan['items'])==2,v.summary.text())
                    events.append('preview')
                    self.press(v,v.start)
                elif isinstance(v,QDialog) and v.windowTitle().startswith('导出结果 ·'):
                    self.shot(v,'核对表已导出')
                    events.append('done')
                    v.accept()
            except BaseException:
                self.failed.append(traceback.format_exc())
                if v:v.reject()
        timer=QTimer(w)
        timer.setInterval(70)
        timer.timeout.connect(dispatch)
        timer.start()
        try:
            from unittest.mock import patch
            # Preselect only the fixture destination. The preview, grouped
            # export, publication, reopening and receipts remain unmodified.
            with patch('export_locations.directory',return_value=str(self.root/'exports')):
                self.press(w,w.reference_btn)
        finally:
            timer.stop()
        require(events==['preview','done'],events)
        require(len(list((self.root/'exports').rglob('*.xlsx')))==2,'两份分仓加工核对表')


def start_smoke(app,win,args):
    root,mode=validate(args)
    driver=Trace(app,win,root,mode)
    QTimer.singleShot(620,lambda:driver.run(False))
