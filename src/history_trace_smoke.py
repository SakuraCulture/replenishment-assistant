"""Native Windows checks on explicitly isolated signing and fulfillment records."""
import json
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QTimer
from PySide6.QtTest import QTest

from history_ui import ArchiveDialog
from performance_counters import Counters
from version_info import diagnostic


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    fixture=json.loads((root/'synthetic.json').read_text('utf-8'))
    if (fixture.get('synthetic') is not True or fixture.get('live_platform') is not False
            or Path(app.data_root).resolve()!=root/'settings'):
        raise ValueError('需要隔离的历史追溯资料')
    mode=args[1] if len(args)>1 else 'workflow'
    viewport=tuple(map(int,args[2].split('x'))) if len(args)>2 else None
    checks, timing, images = [], {}, []
    report={**diagnostic(),'synthetic':True,'passed':False,'checks':checks,'timing':timing,'images':images}
    moments=[]
    ram=[0,0]
    dialog=None
    resource= Counters()
    timer=QTimer(win)
    timer.setInterval(20)

    def tick():
        moments.append(time.perf_counter())
        main=resource.process().get('working_bytes',0) or 0
        total=main
        if dialog is not None:
            for reader in (dialog.reader, getattr(dialog,'life_reader',None),
                           getattr(dialog.children_views.get(2),'reader',None),win.history_reader):
                if reader is not None and reader.proc is not None and reader.proc.is_alive():
                    total+=resource.process(reader.proc.pid,reader.proc.sentinel).get('working_bytes',0) or 0
        ram[0]=max(ram[0],main);ram[1]=max(ram[1],total)

    timer.timeout.connect(tick)

    def expect(ok,message):
        if not ok:
            raise AssertionError(message)
        checks.append(message)

    def wait(test,message,timeout=60):
        end=time.monotonic()+timeout
        while time.monotonic()<end and not test():
            QTest.qWait(20)
        expect(test(),message)

    def measured(name,start,test,message):
        begin=time.perf_counter()
        start()
        wait(test,message)
        timing[name]=round(time.perf_counter()-begin,4)

    def shot(name, widget=None):
        app.processEvents()
        target=widget if widget is not None else dialog
        expect(target.grab().save(str(root/(name+'.png'))),'截图 '+name)
        images.append(name+'.png')

    def run():
        nonlocal dialog
        try:
            for host,key in ((win,'jst_generator'),(win,'jst_fulfillment_runner'),(win,'aoxiang_workflows')):
                if timer_:=getattr(getattr(host,key,None),'timer',None):
                    timer_.stop()
            head=fixture['head'];sku=fixture['sku'];version=fixture['before_revision']
            timer.start()
            begin=time.perf_counter()
            dialog=ArchiveDialog(win,head)
            modern=hasattr(dialog,'signed')
            report['mode']=mode
            report['dpi']=dialog.devicePixelRatioF()
            if viewport:
                target=tuple(round(dim/report['dpi']) for dim in viewport)
                dialog.resize(*target)
            dialog.show()
            wait(lambda:dialog.selected is not None,'历史签发窗口载入')
            timing['open']=round(time.perf_counter()-begin,4)
            count=dialog.model.rowCount()
            report['rows']=count
            expect(count==fixture['rows'],'商品记录数量与归档一致')
            if mode=='layout':
                expect(modern,'布局验收使用新版')
                dialog.open_signed()
                QTest.qWait(80)
                verify_layout()
                report['widths']=[dialog.signed.table.width(),dialog.signed.table.height()]
                report['viewport']=[round(dialog.width()*report['dpi']),round(dialog.height()*report['dpi'])]
                shot('布局')
                dialog.open_lifecycle()
                life=dialog.children_views[1]
                wait(lambda:hasattr(life,'view'),'紧凑窗口履约资料可读取')
                expect(life.trace.table.height()>90 and life.trace.primary.isVisible()
                       and dialog.rect().contains(QRect(life.trace.primary.mapTo(dialog,QPoint()),life.trace.primary.size())),
                       '履约主表和当前操作可见')
                dialog.open_evidence(fixture['sku'])
                audit=dialog.children_views[2]
                wait(lambda:audit.loaded_key is not None,'紧凑窗口决策依据可读取')
                expect(audit.export_btn.isVisible() and audit.stack.height()>100
                       and dialog.rect().contains(QRect(audit.export_btn.mapTo(dialog,QPoint()), audit.export_btn.size())),
                       '决策主内容和导出入口可见')
                shot('布局-决策')
                report['passed']=True
                return
            if modern:
                wait(lambda:dialog.overview.life is not None,'订单总览载入真实履约状态')
                expect(dialog.tabs.count()==4 and not dialog.tabs.tabBar().drawBase(),'四工作区及无黑框页签')
                if mode=='workflow':
                    shot('01-订单总览')
                dialog.open_signed()
            else:
                dialog.tabs.setCurrentIndex(0)
            if mode=='workflow':
                shot('02-签发明细')
            measured('search',lambda:(dialog.search.setText(sku),dialog.filter()),
                     lambda:dialog.model.rowCount()==1,'按精确编码定位且不混淆同名商品')
            dialog.table.selectRow(0)
            if mode=='workflow':
                if modern:
                    expect(dialog.signed.sku()==sku,'签发主表选择准确')
                    if not dialog.signed.sections.buttons['right'].isChecked():
                        dialog.signed.sections.buttons['right'].click()
                    shot('03-商品决策摘要',dialog.signed.sections.panes['right'])
            measured('evidence',dialog.audit,lambda:2 in dialog.children_views
                     and dialog.children_views[2].loaded_key==('决策总览',sku),'联动进入当前 SKU 的历史依据')
            audit=dialog.children_views[2]
            if mode=='workflow':
                shot('06-决策总览')
            begin=time.perf_counter()
            audit.scope.setCurrentText('数量形成过程')
            wait(lambda:audit.loaded_key==('数量形成过程',sku),'数量形成过程使用当时快照')
            timing['quantity']=round(time.perf_counter()-begin,4)
            if mode=='workflow':
                if modern:
                    expect(bool(audit.chart.values),'证据完整时绘制数量变化')
                shot('07-数量形成过程')
            begin=time.perf_counter()
            audit.scope.setCurrentText('商品完整计算依据')
            wait(lambda:audit.loaded_key==('商品完整计算依据',sku),'完整技术字段可查')
            timing['evidence_switch']=round(time.perf_counter()-begin,4)
            if mode=='workflow':
                shot('09-完整计算依据')
                for section,filename in (('当时参数','08-当时参数及规则'),('签发前调整','10-人工调整记录')):
                    audit.scope.setCurrentText(section)
                    wait(lambda:audit.loaded_key==(section,sku),'读取 '+section)
                    shot(filename)
                for section in ('商品建议与销量库存','当时商品资料快照','当时新品清单','完整参数与技术资料','单据概况'):
                    audit.scope.setCurrentText(section)
                    wait(lambda:audit.loaded_key==(section,sku),'兼容 '+section)
            deliveries=[]
            begin=time.perf_counter()
            audit.reader.request({'kind':'form_export','head':audit.head,'sku':sku,'business_view':True,
                                  'scope':'商品完整计算依据','path':str(root/'商品计算依据.xlsx')},
                                 deliveries.append,deliveries.append)
            wait(lambda:bool(deliveries),'完整依据导出返回')
            expect((root/'商品计算依据.xlsx').is_file(),'完整依据 XLSX 已落盘')
            timing['export']=round(time.perf_counter()-begin,4)
            if modern:
                dialog.tabs.setCurrentIndex(1)
                measured('warm_tab',lambda:dialog.tabs.setCurrentIndex(3),
                         lambda:audit.loaded_key is not None,'切回已打开的商品依据')
            else:
                dialog.tabs.setCurrentIndex(0)
                measured('warm_tab',lambda:dialog.tabs.setCurrentIndex(2),
                         lambda:audit.loaded_key is not None,'切回已打开的商品依据')
            if modern and mode=='workflow':
                audit.locate(fixture['zero'],'决策总览',True)
                wait(lambda:audit.loaded_key==('决策总览',fixture['zero']),'未签发商品可查')
                expect(audit.summary_values['最终签发'].text().startswith('0')
                       and '目标已覆盖' in audit.reason.text() and audit.threshold.amount==30
                       and audit.threshold.limit==12,'保留零签发与当时资格阈值')
                shot('14-未签发商品依据')
                dialog.open_signed()
                wait(lambda:dialog.signed.model.rowCount()==1,'签发页搜索条件保留')
                from unittest.mock import patch
                from openpyxl import load_workbook
                official = root/'正式签发导出.xlsx'
                with patch('export_locations.save_file',return_value=(str(official), 'Excel (*.xlsx)')):
                    dialog.export_btn.click()
                    wait(lambda:official.is_file() and win.worker is None,'原入口正式导出完整签发单')
                book=load_workbook(official,read_only=True,data_only=True)
                try:
                    exported={str(c) for ws in book for row in ws.values for c in row if c is not None}
                    expect({sku,'00002'} <= exported,'正式导出包含当前商品筛选范围以外的签发 SKU')
                finally:
                    book.close()
                dialog.open_evidence(sku)
                wait(lambda:audit.loaded_key is not None,'回到差异 SKU 并保留商品身份')
                dialog.open_lifecycle()
                data=dialog.children_views[1]
                wait(lambda:hasattr(data,'view'),'履约追踪载入')
                item=next(r for r in data.trace.model.rows if r['sku']==sku)
                expect(item['return']==0 and item.get('purchase') is None and item.get('receipt') is None,
                       '确认填0与未确认履约分别显示')
                expect(item['delta_return']==-24,'回传差量采用同版本签发和已确认回传')
                expect(data.trace.sku()==sku,'履约追踪联动同一商品编码')
                shot('04-履约追踪')
                data.trace.groups.choose('return')
                data.trace.locate(sku)
                expect(data.trace.model.record(data.trace.table.currentIndex())['sku']==sku,
                       '差异页保留同名商品的精确身份')
                shot('05-商品生命周期差异')
            begin=time.perf_counter()
            dialog.rev.setCurrentIndex(dialog.rev.findData(version))
            wait(lambda:dialog.selected is not None and dialog.selected['revision']==version,
                 '切换到指定历史签发版本')
            timing['revision']=round(time.perf_counter()-begin,4)
            if modern:
                frozen=next(p for p in dialog.signed.model.rows if p['sku']==sku)
                expect(frozen['signed']==fixture['before'],'旧版签发保留原数量')
                dialog.open_lifecycle()
                older=dialog.children_views[1]
                wait(lambda:hasattr(older,'view'),'旧版独立履约读取')
                item=next(r for r in older.trace.model.rows if r['sku']==sku)
                expect(item.get('return') is None,'新版的回传未进入旧版')
            if mode=='workflow':
                if modern:
                    dialog.open_signed()
                    dialog.signed.locate(sku,True)
                    shot('11-历史版本切换')
                    for b in dialog.signed.sections.buttons.values():
                        if b.isChecked():
                            b.click()
                    expect(all(pane.isHidden() for pane in dialog.signed.sections.panes.values()),'签发侧栏均可折叠')
                    expect(set(dialog.pref['signed']['hidden'])=={'left','right'},'侧栏折叠偏好预留给下次打开')
                    shot('12-收起侧栏')
                    dialog.showMaximized()
                    QTest.qWait(100)
                    verify_layout()
                    shot('13-最大化')
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            if dialog is not None:
                dialog.grab().save(str(root/'失败界面.png'))
        finally:
            timer.stop()
            report['main_mib']=round(ram[0]/2**20,2)
            report['total_mib']=round(ram[1]/2**20,2)
            report['max_tick_gap_ms']=round(max((b-a for a,b in zip(moments,moments[1:])),default=0)*1000,1)
            if dialog is not None:
                dialog.reject()
                dialog.deleteLater()
            win.job_dirty=False
            win._discard_close=True
            win.close()
            (root/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            QTimer.singleShot(100,lambda:app.exit(0 if report['passed'] else 1))

    def verify_layout():
        expect(dialog.signed.table.height()>110 and dialog.export_btn.isVisible(),'主表及底部导出入口可见')
        expect(dialog.rect().contains(dialog.export_btn.geometry().translated(dialog.export_btn.parent().pos())),
               '底部导出入口在窗口内')

    QTimer.singleShot(120,run)
