"""Windows UI regression on an explicitly isolated, offline store/SKU replay."""
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QDate, QMimeData, QPoint, QPointF, Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton

from result_semantics import order_quantity, order_amount
from version_info import diagnostic


def start_smoke(app, win, args):
    root=Path(args[0]).resolve()
    if (Path(app.data_root).resolve()!=root/'settings' or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
            or os.environ.get('REPLENISHMENT_HOLIDAY_QA')!='local-holiday-regression'
            or json.loads((root/'synthetic.json').read_text('utf8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('跨年回归仅使用显式隔离资料')
    import scheduled_replenishment as sr
    from scheduled_smoke import SyntheticPlatforms
    from timed_task_plan_ui import ScheduleEditor, TaskSettings
    from holiday_scene_ui import SceneDialog
    from warehouse_catalog import Repository as Masters
    from holiday_scenes import all_scenes,connection
    from work_repository import Repository
    from normal_orders import Repository as Orders
    inp=root/'inputs'
    evidence=root/'evidence'
    evidence.mkdir(exist_ok=True)
    baseline=json.loads((inp/'r58.json').read_text('utf8'))
    codes=('CA-REPLAY','CA-CONTROL')
    milk,beer='1553336148708012056','1548568599210487876'
    m=win.scheduled
    manager=win.timed_workbench
    clock=[datetime(2024,12,31,6,29,tzinfo=sr.TZ)]
    today=lambda:clock[0].date().isoformat()
    m.repo.clock=m.dispatch.clock=m.dispatch.plans.clock=manager.repo.clock=lambda:clock[0]
    state={'fail':'','configure':None,'finished':False}
    report=dict(version=diagnostic(),pid=os.getpid(),exe=sys.executable,windows=sys.getwindowsversion().build,
                exe_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),frozen=bool(getattr(sys,'frozen',False)),
                checks=[],samples={},screens=[],timer_ids=[],platform_reads=[],external_order_submissions=0)
    def write():
        (evidence/'结果.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),'utf8')
    def check(condition,title):
        if not condition:raise AssertionError(title)
        report['checks'].append(title)
        write()
    def shot(widget,name):
        file=evidence/(name+'.png')
        assert widget.grab().save(str(file))
        report['screens'].append(file.name)
    def click(widget):
        if not widget.isVisible() or not widget.isEnabled():raise ValueError('入口不可用 '+widget.text())
        QTest.mouseClick(widget,Qt.MouseButton.LeftButton)
    def press(widget,name):
        click(next(b for b in widget.findChildren(QPushButton) if b.isVisible() and b.text()==name))
    def wait(predicate,title):
        end=time.monotonic()+45
        while not predicate():
            if state['fail']:raise RuntimeError(state['fail'])
            if time.monotonic()>end:
                runs=m.repo.list()['items'] if m.repo.exists() else []
                raise TimeoutError(title+' '+win.status.text()+' '+str([(r['state'],r.get('message')) for r in runs])+' '+str(win.states))
            app.processEvents()
            time.sleep(.025)
    def later(fn):
        def run():
            try:fn()
            except Exception:
                state['fail']=traceback.format_exc()
                modal=app.activeModalWidget()
                if modal:modal.reject()
        QTimer.singleShot(70,run)
    auto_seen=[]
    def handle():
        if state['finished']:return
        QTimer.singleShot(75,handle)
        w=app.activeModalWidget()
        if w is None or w in auto_seen:return
        if w.windowTitle()=='选择本轮执行门店与仓':
            auto_seen.append(w);click(w.go)
        elif w.objectName()=='normalConfirm':
            auto_seen.append(w);click(next(b for b in w.buttons() if b.text().startswith('确认归档 ')))
        elif isinstance(w,QMessageBox) and w.windowTitle()=='操作未完成':
            auto_seen.append(w)
            state['fail']=w.text()
            w.accept()
        elif isinstance(w,QMessageBox) and '采用本次新品来源并重算' in w.windowTitle():
            auto_seen.append(w);click(w.button(QMessageBox.StandardButton.Yes))
    class Offline(SyntheticPlatforms):
        def __init__(self,cancel):
            manifest={'files':[]}
            for code in codes:
                p=inp/(today()+'-'+code+'.xlsx')
                manifest['files'].append(dict(file=str(p),warehouse_code=code,sha256=hashlib.sha256(p.read_bytes()).hexdigest()))
            super().__init__(m.repo,Masters(root/'settings').catalogs(),manifest,cancel,{'calls':[]})
            read_accounts=self.catalog_owner.read_status
            self.catalog_owner.read_status=lambda *,include_batches=False:read_accounts()
        def sales(self,runner,basis):
            report['platform_reads'].append([runner.rid,basis['day']])
            return super().sales(runner,basis)
    m.platform=Offline
    def drop_file(day):
        click(win.top_nav[1]);click(win.nav[0])
        win.job_day=day  # Isolated replay clock; the application clock and real platform are untouched.
        if win.sales.paths:
            win.sales.list.selectAll()
            press(win.sales,'移出本次文件列表')
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(str(inp/(day+'.xlsx')))])
        QApplication.sendEvent(win.sales,QDragEnterEvent(QPoint(12,12),Qt.DropAction.CopyAction,mime,
                                                        Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier))
        event=QDropEvent(QPointF(12,12),Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(win.sales,event)
        if not event.isAccepted():raise AssertionError('未接收销量样本')
        wait(lambda:win.loaded and win.worker is None and not win.input_dirty and str(inp/(day+'.xlsx')) in win.sales.paths,'检查销量')
    def capture(tag,results,day):
        fields='E D AU I J H K L V BD P BI AM AN AO AP AS BV _candidate_qty _candidate_amount'.split()
        data={}
        for code in codes:
            result=results[code]
            data[code]=dict(summary=result['summary'],rows={r['E']:{**{k:r.get(k) for k in fields},
                'quantity':order_quantity(r),'amount':order_amount(r)} for r in result['rows']},
                scene={r['E']:r['_holiday_scene'] for r in result['rows'] if '_holiday_scene' in r})
        report['samples'][tag]=data
        write()
        if day in baseline:
            for code in codes:
                if data[code]['scene']:continue
                old=baseline[day][code]
                check(old['rows']==data[code]['rows'] and old['summary']==data[code]['summary'],
                      tag+' '+code+' · 逐款原模型、资格、数量、金额、整单汇总与 r58 签发快照一致')
        return [data[codes[0]]['rows'][s]['quantity'] for s in (milk,beer)]
    def manual(tag):
        click(win.top_nav[1]);click(win.nav[1]);click(win.calculate_btn)
        wait(lambda:win.worker is None and all(c in win.results for c in codes),'等待手动计算')
        click(win.nav[3]);shot(win,tag)
        return capture(tag,win.results,today())
    def edit(first,percentages,shifted=False):
        click(win.nav[0])
        def configure():
            d=app.activeModalWidget()
            assert isinstance(d,SceneDialog)
            if first:
                d.title.setText('签发续作回放' if shifted else '长安跨年')
                start=date.fromisoformat(today()) if shifted else date(2024,12,31)
                for name,offset in [('prep',-2),('start',0),('end',1)]:
                    getattr(d,name).setDate(QDate.fromString(str(start+timedelta(days=offset)),'yyyy-MM-dd'))
                ref='签发日平移参照.csv' if shifted else '平日参照.csv'
                with patch.object(QFileDialog,'getOpenFileName',return_value=(str(inp/ref),'')):
                    press(d,'导入可比日销量')
            else:press(d,'打开场景')
            if first and not shifted:
                d.tabs.setCurrentIndex(0)
                d.shops.search.setText('CA-')
                wait(lambda:set(d.shops.matches)==set(codes),'筛选两家门店')
                click(d.shops.all_matches)
                d.tabs.setCurrentIndex(1)
                d.tag.setCurrentIndex(d.tag.findText('常温乳饮'))
                click(d.skus.all_matches)
                d.pct.setValue(30)
                press(d,'批量设置幅度')
                check(set(d.lines)=={(code,milk) for code in codes},'一次按标签为两家门店同时设置旺仔')
                shot(d,'两家门店批量按标签设置')
                d.targets.selectAll()
                press(d,'从草稿移除选中行')
                check(not d.lines,'移除批量演示草稿后再启用长安范围')
                d.tabs.setCurrentIndex(0)
                press(d.shops,'清空勾选')
            d.tabs.setCurrentIndex(0)
            d.shops.search.setText(codes[0])
            wait(lambda:d.shops.matches==[codes[0]],'按门店筛选')
            click(d.shops.all_matches)
            for tag,pct,sku in [('常温乳饮',percentages[0],milk),('啤酒',percentages[1],beer)]:
                d.tabs.setCurrentIndex(1)
                press(d.skus,'清空勾选')
                d.tag.setCurrentIndex(d.tag.findText(tag))
                check(d.skus.matches==[sku],'商品标签仅命中 '+sku)
                click(d.skus.all_matches)
                d.pct.setValue(pct)
                press(d,'批量设置幅度')
            press(d,'预览供货变化')
            check(d.enable.isEnabled() and len(d.lines)==2 and d.preview_table.rowCount()==2,'预览两条有参照的店品 '+d.status.text())
            values=[[d.preview_table.item(i,j).text() for j in range(d.preview_table.columnCount())] for i in range(2)]
            report.setdefault('previews',[]).append(values)
            view=d.preview_table
            check(all(0<=view.columnViewportPosition(j) and view.columnViewportPosition(j)+view.columnWidth(j)<=view.viewport().width()
                      for j in (5,6,7,8)),'预览首屏同时可见日常件数、趋势已调、场景净调及本轮建议')
            check(all(all(v[i] not in ('—','待核') for i in (5,6,7,8,10)) for v in values),'预览可见趋势已调供货、趋势需求、日常建议和场景净调')
            shot(d,'供货预览-'+str(percentages[0])+('-签发日平移' if shifted else ''))
            press(d,'确认启用')
            check('已启用' in d.status.text(),'从准备数据确认启用 '+d.status.text())
            QTest.keyClick(d,Qt.Key.Key_Escape)
        later(configure);click(win.scene_btn)
        if state['fail']:raise RuntimeError(state['fail'])
    def enable_timer():
        click(win.top_nav[0])
        press(win,'定时补货')
        panel=manager.window.plan_panel
        def choose():
            d=app.activeModalWidget()
            assert isinstance(d,TaskSettings)
            for selector in d.days:
                selector.setCurrentIndex(1)
            d.catalog_source.setCurrentIndex(d.catalog_source.findData('default'))
            for field in d.new_product.values():field.setCurrentIndex(field.findData('dynamic'))
            press(d,'确定')
        def setup():
            d=app.activeModalWidget()
            assert isinstance(d,ScheduleEditor)
            d.name.setText('长安跨年每日回归')
            d.time.setTime(QTime(6,30))
            for check_box in d.days:check_box.setChecked(True)
            d.add_selector.setCurrentIndex(d.add_selector.findData('restock'))
            later(choose);press(d,'添加任务')
            if state['fail']:raise RuntimeError(state['fail'])
            shot(d,'定时计划')
            press(d,'保存并启用')
        later(setup);press(panel,'新建计划')
        if state['fail']:raise RuntimeError(state['fail'])
        check(any(p['enabled'] for p in m.dispatch.plans.specs()),'正常定时计划界面保存并启用')
        manager.window.close()
    def timer_run(day,tag):
        clock[0]=datetime.fromisoformat(day+'T06:30:00+08:00')
        def done():
            if not m.repo.exists():return False
            return any(r['day']==day and r['state']=='COMPLETE' for r in m.repo.list()['items'])
        wait(done,'等待定时自动完成 '+day)
        runs=[r for r in m.repo.list()['items'] if r['day']==day]
        check(len(runs)==1 and runs[0]['trigger']=='timer','定时自动派发且仅产生一轮 '+day)
        rid=runs[0]['id']
        report['timer_ids'].append(rid)
        result={c:m.repo.value(rid,'result:'+c) for c in codes}
        (evidence/(tag+'-回执.json')).write_text(json.dumps(runs[0],ensure_ascii=False,indent=2),'utf8')
        m.open_history()
        dialog=m.dialog
        dialog.tabs.setCurrentIndex(1)
        wait(lambda:not dialog.worker and any(r['id']==rid for r in dialog.records),'在运行记录中找到原任务')
        dialog.runs.selectRow(next(i for i,r in enumerate(dialog.records) if r['id']==rid))
        app.processEvents()
        shot(dialog,tag+'-运行记录')
        dialog.accept()
        return capture(tag,result,day)
    def main():
        handle()
        try:
            drop_file(today())
            check(manual('手动无场景')==[130,1301],'跨年前旺仔与雪花 r58 对照')
            edit(True,(30,-20))
            check(manual('趋势已覆盖')==[130,1301],'涨跌已被日常覆盖，额外调整均为 0')
            edit(False,(80,-35))
            q=manual('手动差额')
            check(q==[134,1279],'只调整覆盖的两天，旺仔加 4 盒、雪花减 22 听')
            check(manual('重复计算')==q,'重复计算从原日常基准开始')
            enable_timer()
            check(timer_run(today(),'定时差额')==q,'同输入手动、定时供货量一致')
            wait(lambda:not m.worker,'等待定时工作线程退出')
            clock[0]=datetime.fromisoformat('2025-01-01T06:29:00+08:00')
            drop_file(today())
            w=manual('元旦只调一天')
            check(timer_run(today(),'定时元旦')==w,'元旦手动与定时只调整一天')
            clock[0]=datetime.fromisoformat('2025-01-02T06:29:00+08:00')
            drop_file(today())
            expired=manual('手动到期')
            check(expired==[165,1123] and not win.results[codes[0]].get('holiday_scene'),'过期自动回到日常模型')
            check(timer_run(today(),'定时到期')==expired,'同一个定时计划到期按日常执行')
            with connection(win.work_repository.path) as db:
                scene=all_scenes(db)
                check(len(scene)==1 and scene[0]['enabled'],'到期验证期间始终没有手动停用场景')
            # Historical orders are read-only. Sign a calendar-shifted copy through the real writer.
            wait(lambda:not m.worker,'到期定时任务退出')
            m.timer.stop()
            m.trigger_stop.set()
            if m.trigger_thread:m.trigger_thread.join(4)
            from work_repository import today as workstation_day
            archive_day=date.fromisoformat(workstation_day())
            clock[0]=datetime.fromisoformat(str(archive_day)+'T06:29:00+08:00')
            drop_file(today())
            edit(True,(80,-35),shifted=True)
            check(manual('签发日平移样本')==q,'平移到可签发业务日，件数与原样本一致')
            click(win.issue_btn)
            orders=Orders.from_existing_work(Repository.open_existing(win.work_repository.path))
            head=orders.head(today(),codes[0])
            check(head is not None,'正常签发入口生成隔离仓单')
            report['signed_head']=head
            clock[0]+=timedelta(days=1)
            drop_file(today())
            repeated=manual('签发后次日抵扣')
            record=next(r['_holiday_scene'] for r in win.results[codes[0]]['rows'] if r['E']==milk)
            check(any(p['prior'] and p.get('prior_used',0)>0 for p in record['parts'])
                  and repeated[0]==record['ordinary'],'沿原仓单抵扣未入在途的追加，本次再加 0 盒')
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            report['screen_status']=win.status.text()
            try:shot(win,'失败现场')
            except Exception:pass
        finally:
            state['finished']=True
            write()
            win._discard_close=True
            win.job_dirty=False
            win.close()
            app.exit(0 if report.get('passed') else 1)
    QTimer.singleShot(250,main)
