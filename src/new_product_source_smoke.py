"""Opt-in Qt acceptance of daily first-fill sources on a marked offline fixture."""
import json
import os
import sys
import time
import traceback
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QScrollArea

import batch_service
import result_semantics as sem
from new_product_sources import STATIC, DYNAMIC, HISTORY, load_manual_defaults
from version_info import diagnostic

SD, HB = '山东仓', '河北仓'
STORES = ('NS01','NS02','NS03')


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    phase = args[1]
    if (phase not in ('prepare','resume','policy','policy-paired','policy-resume','policy-templates','policy-po','policy-home','turnover','turnover-cache') or Path(app.data_root).resolve() != root/'settings'
            or win.work_repository.path.resolve() != root/'settings/workbench.sqlite3'
            or json.loads((root/'synthetic.json').read_text('utf8')) != {'synthetic':True,'live_platform':False}
            or os.environ.get('REPLENISHMENT_TEST_RESOURCE_TOKEN') != 'only-local-newsource-r30'):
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
    def menu_click(title,item):
        from PySide6.QtWidgets import QToolButton
        control=next(b for b in win.findChildren(QToolButton)
                     if b.isVisible() and title in (b.text(),b.accessibleName()) and b.menu() and
                     any(a.text()==item for a in b.menu().actions()))
        menu=control.menu()
        done=[]
        def choose():
            action=next((a for a in menu.actions() if a.text()==item),None)
            if not action or not action.isEnabled():
                menu.close()
                return
            done.append(True)
            QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(action).center())
        QTimer.singleShot(100,choose)
        control.showMenu()
        check(done,title+' · '+item+' '+str([(a.text(),a.isEnabled()) for a in menu.actions()]))

    options=json.loads((root/'operating.json').read_text('utf8')) if (root/'operating.json').is_file() else {}
    def drop(widget, path):
        if widget is win.sales and path=='三店补货建议.xlsx' and options.get('mode') in ('absent','active','shadow'):
            click(win.daily_desk.prepare.version_button)
            return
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
        title=dialog.windowTitle()
        try:
            from signing_review_ui import SigningReview
            if dialog.objectName()=='operatingSelection' and options:
                handled.append(dialog)
                click(button(dialog,'选中筛选结果'))
                shot(dialog,'本日自动采集')
                click(button(dialog,'取消' if options['mode']=='manual' else '采用所选资料'))
            elif isinstance(dialog,SigningReview):
                if dialog.refreshing:return
                handled.append(dialog)
                out=evidence/'签发'
                out.mkdir(exist_ok=True)
                dialog.destination.setText(str(out))
                check(sum(map(len,dialog.warehouses().values()))==4,'三店四仓的签发范围')
                shot(dialog,'核对四张仓单')
                click(dialog.ok)
            elif isinstance(dialog,ImportDialog) and modal['file']:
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
            elif modal.get('handler') and modal['handler'](dialog):
                handled.append(dialog)
            elif isinstance(dialog,QMessageBox):
                raise RuntimeError(title+' · '+dialog.text())
            else:return
            report['dialogs'].append(title)
        except Exception:
            modal['error']=traceback.format_exc()
            if isinstance(dialog,QDialog):dialog.reject()
    def import_file(widget, filename, condition):
        modal['file']=filename
        if widget is win.catalog_buttons[HB] and not widget.isVisible():
            menu_click(HB+'更多操作','导入仓商品原始资料')
        else:
            click(widget)
        wait(lambda:condition() and win.worker is None,'导入 '+filename)
        modal['file']=None
    def modes(sd,hb):
        for wh,mode in ((SD,sd),(HB,hb)):
            combo=win.source_selectors[wh];combo.setFocus()
            QTest.keyClick(combo,Qt.Key.Key_Home if mode==STATIC else Qt.Key.Key_End)
            check(combo.currentData()==mode,wh+' '+combo.currentText())
    def shown_modes():
        return {w:win.source_selectors[w].currentData() for w in (SD,HB)}
    def run_calculation():
        if options:
            if options['mode']=='manual' and 'manual' not in report:
                click(win.nav[0])
                click(win.daily_desk.prepare.version_button)
                report['manual']=True
                shot(win,'未采用自动版本')
            files=win.loaded['intake']['files']
            selected=[r['operating']['ref'] for r in files if r.get('operating')]
            if options['mode']=='manual':
                check(not selected and len(files)==1 and Path(files[0]['path']).name=='三店补货建议.xlsx',
                      '手工原件仍为唯一输入，未使用未确认的自动版本')
            elif options['mode']=='shadow':
                check(not selected and getattr(win.loaded,'secondary',None),'影子路径有同版对照且不接管输入')
            else:
                expected=list(options['refs'].values())
                check(len(selected)==len(expected)==3 and all(expected.count(r)==1 for r in selected),'逐店采用预期版本')
            report['selection']=selected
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
        if (root/'refresh.json').is_file() and phase=='resume':
            state=win.results['NS03']['effective_settings']
            write(phase+'-'+name+'-NS03参数.json',state)
            if name=='草稿重开重跑':
                check(state['budget']==0 and not state.get('holiday_scenes'),
                      '三店原稿保留 NS03 的零预算，不引用后来发布的活动')
            elif name in ('明确重算','失败后按原清单重试'):
                scene=json.loads((root/'refresh.json').read_text('utf8'))['scene']
                active=state.get('holiday_scenes',{}).get('items',{}).get('DAY46',[])
                check(state['budget']==450.5 and len(active)==1 and active[0]['id']==scene['id'],
                      '新作业与其重试采用新预算和新活动 '+name)
        report['calculations'][name]=stores
        write(phase+'-'+name+'.json',stores)
        return stores
    def prepare():
        click(win.top_nav[1]);click(win.nav[0])
        check(shown_modes()=={SD:DYNAMIC,HB:DYNAMIC},'没有保存默认时，两仓全商品档案初始采用动态识别')
        modes(STATIC,STATIC);modes(STATIC,DYNAMIC)
        expected={SD:STATIC,HB:DYNAMIC}
        check(load_manual_defaults(win.repository.folder)==expected and not win.job_dirty,
              '分仓选择立即保存，无需保存草稿')
        click(win.top_nav[0]);click(win.top_nav[1]);click(win.nav[0])
        check(shown_modes()==expected,'返回首页再进入准备数据，山东静态、河北动态')
        menu_click('更多操作','新建今日草稿')
        check(shown_modes()==expected,'新建今日草稿仍采用手工默认')
        shot(win,'新建后分仓默认')
        import_file(win.focus_import_btn,'运营清单V1.xlsx',lambda:win.offered_focus and win.offered_focus['name']=='运营清单V1')
        modes(STATIC,STATIC);shot(win,'双仓静态')
        drop(win.sales,'三店补货建议.xlsx')
        wait(lambda:win.loaded and win.worker is None,'检查输入文件')
        run_calculation();both=capture('双仓静态')
        sd,hb=both['NS01'],both['NS02']
        check(sd['context']['warehouses'][SD]['revision']==hb['context']['warehouses'][HB]['revision']==win.offered_focus['revision'],'两仓引用同一运营版本')
        check((sd['rows']['SAME']['quantity'],hb['rows']['SAME']['quantity'])==(12,30),'同一商品实际按山东12、河北30执行')
        click(win.nav[0]);modes(STATIC,DYNAMIC);shot(win,'静态动态混用')
        check(sem.order_quantity(next(r for r in win.results['NS02']['rows'] if r['E']=='SAME'))==30,
              '准备数据切换来源后，明确重算前保留原结果')
        run_calculation();mixed=capture('混合');r=mixed['NS02']['rows']
        check((r['DAY45']['quantity'],r['DAY46']['quantity'],r['DAY0']['quantity'])==(30,0,30),'河北第45、46、0天执行量30、0、30')
        check(all(r[s]['source']['state']=='待核' for s in ('NODATE','BAD')),'空白及无效日期均待核')
        if win.store_ui('NS03').get('secondary')==SD:
            same=mixed['NS03']['rows']['SAME'];edge=mixed['NS03']['rows']['DAY45']
            check((same['warehouse'],same['source']['mode'],same['quantity'])==(SD,STATIC,12)
                  and (edge['warehouse'],edge['source']['mode'],edge['quantity'])==(HB,DYNAMIC,30),
                  '同店同次计算中，山东静态12件、河北动态30件')
        click(win.nav[3]);menu_click('更多','仅确认归档')
        check(win.orders.head(win.job_day,'NS02') is not None,'混合模式归档成功')
        real_run=batch_service.run
        def hold(*args,**kwargs):
            kwargs['system']=lambda:{'commit_limit_bytes':16*1024**3,'commit_total_bytes':16*1024**3}
            return real_run(*args,**kwargs)
        with patch.object(batch_service,'run',side_effect=hold):
            click(win.nav[1]);click(win.calculate_btn)
            wait(lambda:any('提交余量' in win.states[s].get('error','') for s in STORES),'等待排队任务')
            click(win.stop_btn);wait(lambda:win.worker is None,'暂停')
            check(all(win.states[s]['state']=='已停止' for s in STORES),'原批已停止，三店保留待续作')
            shot(win,'停止原批')
        click(win.save_job_btn)
        check(any(r['day']==win.job_day for r in win.work_repository.list_jobs()),'暂停后的原作业草稿已保存')
        frozen=win.snapshot()['calculation_resume']['settings']
        write('原任务.json',{'stores':list(frozen),'contexts':{s:v['monthly_first_fill'] for s,v in frozen.items()},
                            'static':win.offered_focus['revision'],'hb':win.catalogs[HB]['revision'],'day':win.job_day})
        click(win.nav[0])
        import_file(win.focus_import_btn,'运营清单V2.xlsx',lambda:win.offered_focus['name']=='运营清单V2')
        old=win.catalogs[HB]['revision']
        import_file(win.catalog_buttons[HB],'河北仓全商品档案V2.xlsx',lambda:win.catalogs[HB]['revision']!=old)
        shot(win,'新名单新仓档');check(not win.input_dirty,'更新默认资料后原作业仍可续作')
        modes(DYNAMIC,STATIC)
        check(load_manual_defaults(win.repository.folder)=={SD:DYNAMIC,HB:STATIC},'退出前两仓改选立即写入默认')
    def resume():
        original=json.loads((evidence/'原任务.json').read_text('utf8'))
        click(win.top_nav[1]);click(win.nav[0])
        defaults={SD:DYNAMIC,HB:STATIC}
        check(shown_modes()==defaults,'退出软件重开后，仍采用各仓上次选择')
        shot(win,'退出重开后的默认')
        click(win.top_nav[0])
        click(win.home_console.resume_btn)
        wait(lambda:win.loaded and win.worker is None,'重开保存草稿')
        click(win.nav[0])
        check(shown_modes()=={SD:STATIC,HB:DYNAMIC} and load_manual_defaults(win.repository.folder)==defaults,
              '旧草稿恢复原来的来源选择，手工默认仍为退出前的新选择')
        modes(DYNAMIC,STATIC)
        click(win.nav[2])
        check(all(win.states[s]['state']=='已停止' for s in STORES),'重开后原批仍有三店可续作')
        for store in STORES:
            desk=getattr(win,'daily_desk',None)
            if desk:
                wait(lambda:store in desk.execution.table.source.values, '执行表保留失败门店')
                desk.execution.table.focus_key(store);click(desk.execution.once)
            else:
                i=win.run_codes.index(store);click(win.task_table.cellWidget(i,4))
            wait(lambda:win.worker is None and win.states[store]['state']=='已完成','原批重跑 '+store)
        restored=capture('草稿重开重跑')
        check(all(restored[s]['context']==original['contexts'][s] for s in STORES),
              '重开并切换准备来源后，三店续作仍沿用原业务日、模式、静态名单和动态仓档')
        check(restored==json.loads((evidence/'prepare-混合.json').read_text('utf8')),
              '恢复结果与原版逐店逐商品相同')
        shot(win,'原草稿续作完成')
        click(win.nav[0])
        click(win.save_job_btn)
        wait(lambda:win.worker is None and not win.job_dirty,'保留原批续作结果')
        menu_click('更多操作','新建今日草稿')
        check(win.loaded is None and win.catalogs[HB]['revision']!=original['hb'],
              '明确新建后检查当前仓资料，原批未切换版本')
        modes(STATIC,DYNAMIC)
        drop(win.sales,'三店补货建议.xlsx')
        wait(lambda:win.loaded and win.worker is None,'重新检查当前仓资料')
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
        with patch.object(batch_service,'run',side_effect=OSError('合成计算调度失败')):
            click(win.calculate_btn);wait(lambda:win.worker is None,'可恢复的计算失败')
            check(all(win.states[s]['state']=='计算失败' for s in STORES),'三店如实显示计算失败')
            shot(win,'失败待重试')
        click(win.nav[0])
        import_file(win.focus_import_btn,'运营清单V1.xlsx',lambda:win.offered_focus['name']=='运营清单V1')
        click(win.nav[2]);click(win.retry_btn)
        wait(lambda:win.worker is None and all(win.states[s]['state']=='已完成' for s in STORES),'失败重试')
        retried=capture('失败后按原清单重试')
        check(retried==updated,'失败后修改运营清单，重试逐行仍与失败前版本的计算完全一致')
    def run():
        QTimer.singleShot(30,handle)
        try:
            modal['menu_click']=menu_click
            if phase.startswith('turnover'):
                import turnover_smoke
                turnover_smoke.exercise(win,modal,report,click,wait,drop,shot,check,button,run_calculation)
            elif phase.startswith('policy'):
                import daily_policy_smoke
                daily_policy_smoke.exercise(win,modal,report,evidence,click,wait,drop,shot,check,button,
                                            modes,import_file,run_calculation,capture,write)
            else:(prepare if phase=='prepare' else resume)()
            if modal['error']:raise RuntimeError(modal['error'])
            report['passed']=True
        except Exception:
            report.update(passed=False,error=traceback.format_exc())
            shot(win,'异常现场')
        finally:
            modal['done']=True;write(phase+'-report.json',report)
            win._discard_close=True;win.close()
    QTimer.singleShot(400,run)
