"""Opt-in Qt acceptance of daily first-fill sources on a marked offline fixture."""
import json
import os
import sys
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QScrollArea

import calculation_receipts
import result_semantics as sem
from new_product_sources import STATIC, DYNAMIC, HISTORY
from version_info import diagnostic

SD, HB = '山东仓', '河北仓'
STORES = ('NS01','NS02','NS03')


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    phase = args[1]
    if (phase not in ('prepare','resume') or Path(app.data_root).resolve() != root/'settings'
            or win.work_repository.path.resolve() != root/'settings/workbench.sqlite3'
            or json.loads((root/'synthetic.json').read_text('utf8')) != {'synthetic':True,'live_platform':False}
            or os.environ.get('REPLENISHMENT_TEST_RESOURCE_TOKEN') != 'only-local-newsource115'):
        raise ValueError('仅允许独立合成资料与固定验收场景')
    inputs, evidence = root/'inputs', root/'evidence'
    evidence.mkdir(exist_ok=True)
    report = {'phase':phase, 'pid':os.getpid(), 'frozen_exe':bool(getattr(sys,'frozen',False)),
              'checks':[], 'screenshots':[], 'calculations':{}, 'dialogs':[], **diagnostic()}
    modal = {'file':None, 'review':None, 'done':False, 'error':None}
    handled = []
    def write(name, obj):
        (evidence/name).write_text(json.dumps(obj,ensure_ascii=False,indent=2),'utf8')
    def check(condition, label):
        if not condition:raise AssertionError(label)
        report['checks'].append(label)
    def shot(widget, name):
        file=phase+'-'+name+'.png'
        widget.repaint()
        if not widget.grab().save(str(evidence/file)):raise OSError(file)
        report['screenshots'].append(file)
    def button(parent, name):
        return next(b for b in parent.findChildren(QPushButton) if b.isVisible() and b.text()==name)
    def click(widget):
        if not widget.isVisible() or not widget.isEnabled():
            raise AssertionError('入口不可操作：'+widget.text())
        ancestor=widget.parentWidget()
        while ancestor:
            if isinstance(ancestor,QScrollArea):ancestor.ensureWidgetVisible(widget)
            ancestor=ancestor.parentWidget()
        QTest.mouseClick(widget,Qt.MouseButton.LeftButton)
    def wait(predicate, label):
        stop=time.monotonic()+75
        while not predicate():
            if modal['error']:raise RuntimeError(modal['error'])
            if time.monotonic()>stop:raise TimeoutError(label+' · '+win.status.text())
            app.processEvents();time.sleep(.014)
        if modal['error']:raise RuntimeError(modal['error'])
    def drop(widget, path):
        file=inputs/path
        if not file.is_file():raise FileNotFoundError(file)
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(str(file))])
        enter=QDragEnterEvent(QPoint(12,12),Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget,enter)
        event=QDropEvent(QPointF(12,12),Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget,event)
        if not event.isAccepted():raise AssertionError('界面没有接收文件：'+path)
    def handle():
        if modal['done']:return
        QTimer.singleShot(65,handle)
        dialog=app.activeModalWidget()
        if dialog is None or dialog in handled:return
        from import_ui import ImportDialog
        from history_ui import ArchiveDialog
        from host_resource_ui import Operations
        title=dialog.windowTitle()
        try:
            if isinstance(dialog,ImportDialog) and modal['file']:
                handled.append(dialog);drop(dialog,modal['file']);click(dialog.go)
            elif dialog.objectName()=='focusMapping':
                handled.append(dialog);click(button(dialog,'读取并预览'))
            elif dialog.objectName()=='focusConfirm':
                handled.append(dialog);shot(dialog,Path(modal['file']).stem+'确认')
                click(button(dialog,'确认采用静态清单'))
            elif title in ('确认更新并保存仓资料','采用本次新品来源并重算'):
                handled.append(dialog);shot(dialog,title);click(dialog.button(QMessageBox.StandardButton.Yes))
            elif dialog.objectName()=='dailyOverwrite':
                handled.append(dialog);click(button(dialog,'覆盖当天记录'))
            elif title=='选择本轮执行门店与仓':
                handled.append(dialog);click(dialog.go)
            elif dialog.objectName()=='normalConfirm':
                handled.append(dialog)
                click(next(b for b in dialog.buttons() if b.text().startswith('确认归档 ')))
            elif isinstance(dialog,ArchiveDialog) and modal['review']:
                if 2 not in dialog.children_views:return
                audit=dialog.children_views[2]
                if not audit.loaded_key:return
                if audit.scope.currentText()!=HISTORY:
                    audit.scope.setCurrentText(HISTORY)
                    return
                if audit.loaded_key[0]!=HISTORY:return
                handled.append(dialog)
                name=modal['review'];rows=audit.model.rows
                report.setdefault('signed_lists',{})[name]=rows
                shot(dialog,'签发快照-'+name);dialog.reject()
            elif isinstance(dialog,Operations) and modal.get('job'):
                if modal.get('recovering'):return
                modal['recovering']=True
                original=modal['job']
                i=next(i for i,row in enumerate(dialog.items) if row[0]==original and row[1]=='NS02')
                dialog.table.selectRow(i);click(button(dialog,'继续原操作'))
                check('已查回' in dialog.note.text(),'原编号继续原操作：'+dialog.note.text())
                shot(dialog,'按原编号恢复');handled.append(dialog);dialog.reject()
            elif isinstance(dialog,QMessageBox):
                raise RuntimeError(title+' · '+dialog.text())
            else:return
            report['dialogs'].append(title)
        except Exception:
            modal['error']=traceback.format_exc()
            if isinstance(dialog,QDialog):dialog.reject()
    def import_file(widget, filename, condition):
        modal['file']=filename
        click(widget)
        wait(lambda:condition() and win.worker is None,'导入 '+filename)
        modal['file']=None
    def modes(sd,hb):
        for wh,mode in ((SD,sd),(HB,hb)):
            combo=win.source_selectors[wh];combo.setFocus()
            QTest.keyClick(combo,Qt.Key.Key_Home if mode==STATIC else Qt.Key.Key_End)
            check(combo.currentData()==mode,wh+' '+combo.currentText())
    def run_calculation():
        click(win.nav[1]);click(win.calculate_btn)
        wait(lambda:win.worker is None,'等待门店计算')
        check(all(win.states[s]['state']=='已完成' for s in STORES),'三店计算完成 '+str(win.states))
    def capture(name):
        stores={}
        for store in STORES:
            result=win.results[store];context=result['effective_settings']['monthly_first_fill']
            rows={r['E']:{'source':r['_meta']['new_product_source'],'quantity':sem.order_quantity(r),
                          'first_fill':r.get('_new_requested',0),'warehouse':r['AU'],'sales':r['J'],
                          'available':r['K'],'transit':r['L'],'carton':r['BD'],'explanation':sem.explanation(r)}
                  for r in result['rows']}
            stores[store]={'context':context,'rows':rows}
        report['calculations'][name]=stores
        write(phase+'-'+name+'.json',stores)
        return stores
    def gate(state):
        spec={'token':'only-local-newsource115','point':state}
        if state=='hold':
            spec['counters']={'physical_total_bytes':16*1024**3,'physical_available_bytes':780*1024**2,
                              'commit_limit_bytes':32*1024**3,'commit_total_bytes':12*1024**3}
        temp=root/'resource-sample.next';temp.write_text(json.dumps(spec),'utf8')
        os.replace(temp,root/'resource-sample.json')
    def prepare():
        click(win.top_nav[1]);click(win.nav[0])
        import_file(win.focus_import_btn,'运营清单V1.xlsx',lambda:win.offered_focus and win.offered_focus['name']=='运营清单V1')
        modes(STATIC,STATIC);shot(win,'双仓静态')
        drop(win.sales,'三店补货建议.xlsx')
        wait(lambda:win.loaded and win.worker is None,'检查输入文件')
        run_calculation();both=capture('双仓静态')
        sd,hb=both['NS01'],both['NS02']
        check(sd['context']['warehouses'][SD]['revision']==hb['context']['warehouses'][HB]['revision']==win.offered_focus['revision'],'两仓引用同一运营版本')
        check((sd['rows']['SAME']['quantity'],hb['rows']['SAME']['quantity'])==(12,30),'同一商品实际按山东12、河北30执行')
        click(win.nav[0]);modes(STATIC,DYNAMIC);shot(win,'静态动态混用')
        run_calculation();mixed=capture('混合');r=mixed['NS02']['rows']
        check((r['DAY45']['quantity'],r['DAY46']['quantity'],r['DAY0']['quantity'])==(30,0,30),'河北第45、46、0天执行量30、0、30')
        check(all(r[s]['source']['state']=='待核' for s in ('NODATE','BAD')),'空白及无效日期均待核')
        click(win.nav[3]);click(win.issue_btn)
        check(win.orders.head(win.job_day,'NS02') is not None,'混合模式归档成功')
        gate('hold')
        try:
            before={r['job'] for r in calculation_receipts.items(win.work_repository.path)}
            click(win.nav[1]);click(win.calculate_btn)
            def accepted():
                return [r for r in calculation_receipts.items(win.work_repository.path) if r['job'] not in before]
            wait(lambda:len(accepted())==3 and win.worker is not None,'等待原计算受理')
            rows=accepted()
            click(win.stop_btn);wait(lambda:win.worker is None,'暂停')
            check(all(win.states[s]['state']=='已停止' for s in STORES),'原批已停止，三店保留待续作')
            shot(win,'停止原批')
            click(win.save_job_btn)
            write('原任务.json',{'job':rows[0]['job'],'rows':rows,'static':win.offered_focus['revision'],
                              'hb':win.catalogs[HB]['revision'],'day':win.job_day})
        finally:gate('release')
        click(win.nav[0])
        import_file(win.focus_import_btn,'运营清单V2.xlsx',lambda:win.offered_focus['name']=='运营清单V2')
        old=win.catalogs[HB]['revision']
        import_file(win.catalog_buttons[HB],'河北仓全商品档案V2.xlsx',lambda:win.catalogs[HB]['revision']!=old)
        shot(win,'新名单新仓档');check(not win.input_dirty,'更新默认资料后原作业仍可续作')
    def resume():
        original=json.loads((evidence/'原任务.json').read_text('utf8'))
        click(button(win,'继续已保存的今日草稿'))
        wait(lambda:win.loaded and win.worker is None,'重开保存草稿')
        click(win.nav[2])
        check(all(win.states[s]['state']=='已停止' for s in STORES),'重开后原批仍有三店可续作')
        for store in STORES:
            i=win.run_codes.index(store);click(win.task_table.cellWidget(i,4))
            wait(lambda:win.worker is None and win.states[store]['state']=='已完成','原批重跑 '+store)
        restored=capture('草稿重开重跑')
        check(restored['NS01']['context']['focus']['revision']==original['static'] and
              restored['NS02']['context']['warehouses'][HB]['revision']==original['hb'],'三店原任务重新计算沿用两项旧版本')
        click(win.top_nav[0]);modal['job']=original['job']
        click(win.resource_operations);modal.pop('job')
        part=next(r for r in calculation_receipts.items(win.work_repository.path,original['job']) if r['store']=='NS02')
        check(part['state']=='committed','同一计算编号已提交，回执可查')
        report['same_job_receipt']=part
        click(win.top_nav[1]);click(win.nav[0]);click(win.load_btn)
        wait(lambda:win.worker is None and win.catalogs[HB]['revision']!=original['hb'],'重新检查当前仓资料')
        run_calculation();updated=capture('明确重算')
        check(updated['NS01']['rows']['SAME']['quantity']==0 and updated['NS01']['rows']['V2ONLY']['quantity']==12,'明确重算采用运营清单V2')
        check(updated['NS02']['rows']['DAY45']['quantity']==0 and updated['NS02']['rows']['DAY46']['quantity']==42,'明确重算采用河北新档和新首铺数')
        click(win.top_nav[2]);wait(lambda:len(win.archive_orders)>0,'历史仓单')
        for store in ('NS01','NS02'):
            i=next(i for i,o in enumerate(win.archive_orders) if o['store']==store)
            b=next(win.archive_table.cellWidget(i,c) for c in range(win.archive_table.columnCount())
                   if isinstance(win.archive_table.cellWidget(i,c),QPushButton) and win.archive_table.cellWidget(i,c).text()=='查看单据')
            modal['review']=store;click(b);modal['review']=None
            rows=report['signed_lists'][store]
            check(any(r[1]=='OUTSIDE' for r in rows),'历史清单保留门店输入外的清单商品 '+store)
            check(any(r[3]==(original['static'] if store=='NS01' else original['hb']) for r in rows),'历史签发采用原清单版本 '+store)
        # A recoverable rejection before the calculation journal accepts this batch.
        # This fixture creates no external orders or disk-pressure simulation.
        click(win.top_nav[1]);click(win.nav[1])
        token='new-product-retry'
        os.environ['REPLENISHMENT_TEST_FAULT_TOKEN']=token
        try:
            (root/'fault.json').write_text(json.dumps({'token':token,'phase':'before_accept','effect':'raise'}),'utf8')
            click(win.calculate_btn);wait(lambda:win.worker is None,'可恢复的计算失败')
            check(all(win.states[s]['state']=='计算失败' for s in STORES),'三店如实显示计算失败')
            shot(win,'失败待重试')
        finally:
            os.environ.pop('REPLENISHMENT_TEST_FAULT_TOKEN',None)
        click(win.nav[0])
        import_file(win.focus_import_btn,'运营清单V1.xlsx',lambda:win.offered_focus['name']=='运营清单V1')
        click(win.nav[2]);click(win.retry_btn)
        wait(lambda:win.worker is None and all(win.states[s]['state']=='已完成' for s in STORES),'失败重试')
        retried=capture('失败后按原清单重试')
        check(retried==updated,'失败后修改运营清单，重试逐行仍与失败前版本的计算完全一致')
    def run():
        QTimer.singleShot(30,handle)
        try:
            (prepare if phase=='prepare' else resume)()
            if modal['error']:raise RuntimeError(modal['error'])
            report['passed']=True
        except Exception:
            report.update(passed=False,error=traceback.format_exc())
            shot(win,'异常现场')
        finally:
            modal['done']=True;write(phase+'-report.json',report)
            win._discard_close=True;win.close()
    QTimer.singleShot(400,run)
