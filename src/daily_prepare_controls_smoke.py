"""Native preparation controls with isolated warehouse replies and real workbook imports."""
from contextlib import closing
import copy
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QMessageBox

from app_defaults import WAREHOUSES
from version_info import diagnostic


def warehouse_fixture(folder, warehouse, day, qty):
    from openpyxl import Workbook
    import warehouse_catalog as catalog

    day = date.fromisoformat(day)
    path = folder / f'{warehouse}-样本-{qty}.xlsx'
    with closing(Workbook()) as book:
        sheet = book.active
        sheet.append([*catalog.ARCHIVE_REQUIRED, '首次入库时间', '虚拟分类'])
        for code, tag, age in (('1001', '必卖清单', 2), ('1002', '', 70), ('1003', '必卖清单', 9)):
            sheet.append([code, '休闲食品', 3, 1, '启用', qty, '验收商品 '+code,
                          (day-timedelta(days=120)).isoformat(), tag, qty,
                          (day-timedelta(days=age)).isoformat(), ''])
        book.save(path)
    return catalog.import_catalog(path, warehouse)


class WarehouseReplies:
    """Allow the original connection owner and sync loop to exercise two independent warehouse outcomes."""
    def __init__(self, folder):
        self.folder=folder
        self.running=True
        self.error=None
        self.accounts=[{'warehouse':w,'mappingVerified':True,'enabled':True} for w in WAREHOUSES]
        self.requests=[]
        self.batches={}
        self.fail={WAREHOUSES[1]}
        self.delay=.7

    def start(self):
        return {'warehouse_slots':True}

    def close(self, timeout):
        self.running=False
        return True

    def request(self, action, **values):
        if action=='session.release':
            return {'idle':True}
        if action=='sync.start':
            batch_id=values['operation_id']
            warehouses=tuple(i['warehouse'] for i in values['items'])
            self.requests.append(warehouses)
            self.batches[batch_id]={'id':batch_id,'purpose':values['purpose'],'items':[
                dict(i,id=f'{batch_id}-{index}',account={'warehouse':i['warehouse']},stage='QUEUED')
                for index,i in enumerate(values['items'])], 'started':time.monotonic(), 'stopped':False}
            return {'batch_id':batch_id}
        if action=='sync.status':
            batch=self.batches.get(values.get('batch_id'))
            if batch is None:
                return {'accounts':self.accounts,'batches':[],'rebind_required':{},'active':None,'running':False}
            running=not batch['stopped'] and time.monotonic()-batch['started']<self.delay
            if not running:
                batch['state']='STOPPED' if batch['stopped'] else 'FILES_READY'
                for item in batch['items']:
                    if item.get('adoption'):
                        continue
                    if batch['stopped']:
                        item.update(stage='CANCELLED_BEFORE_SUBMIT')
                    elif item['account']['warehouse'] in self.fail:
                        item.update(stage='FAILED_CONFIRMED',error={'message':'合成回执 · 本仓导出未完成'})
                    else:
                        item.update(stage='READY_TO_ADOPT',receipt={'fixture':True})
            active={'phase':{'warehouse':batch['items'][0]['account']['warehouse'],
                             'message':'正在核验合成仓商品资料'}} if running else None
            return {'accounts':self.accounts,'batches':[copy.deepcopy(batch)],'active':active,'running':running}
        if action=='sync.acknowledge_adoption':
            batch=self.batches[values['batch_id']]
            item=next(i for i in batch['items'] if i['id']==values['item_id'])
            item.update(stage='APPLIED',adoption=values['receipt'])
            return {}
        if action=='sync.stop':
            self.batches[values['batch_id']]['stopped']=True
            return {}
        raise AssertionError(action)


def start_smoke(app, win, args):
    root=Path(args[0]).resolve()
    if (app.data_root.resolve()!=root/'settings' or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
            or Path(os.environ['LOCALAPPDATA']).resolve()!=root/'local'
            or json.loads((root/'synthetic.json').read_text('utf-8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('仅允许独立合成资料')
    mode, viewport=args[1:3]
    report={**diagnostic(), 'passed':False,'checks':[],'images':[],
            'frozen':bool(getattr(sys,'frozen',False)), 'quantities':{}}
    errors=[]

    def check(condition, text):
        if not condition:
            raise AssertionError(text)
        report['checks'].append(text)

    def wait(predicate, text):
        end=time.monotonic()+18
        while not predicate() and time.monotonic()<end and not errors:
            QTest.qWait(20)
        if errors:
            raise AssertionError(errors)
        check(predicate(),text)

    def shot(name, widget=win):
        app.processEvents()
        window=widget.grab()
        check(window.save(str(root/(name+'.png'))),'已截图 '+name)
        report['images'].append(name+'.png')

    def click(control):
        assert control.isVisible() and control.isEnabled(), control.accessibleName() or control.text()
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)

    def dialog(action, expected, handler=lambda d:d.reject()):
        seen=[]
        deadline=time.monotonic()+8

        def visit():
            if seen:
                return
            d=app.activeModalWidget()
            if d is None or (expected not in d.windowTitle() and expected!=d.objectName()):
                if time.monotonic()<deadline:
                    QTimer.singleShot(30,visit)
                elif d is not None:
                    errors.append('意外窗口 · '+d.windowTitle())
                    d.reject()
                return
            seen.append(d)
            try:
                handler(d)
            except Exception:
                errors.append(traceback.format_exc())
                d.reject()
        QTimer.singleShot(28,visit)
        action()
        check(bool(seen) and not errors,'打开 '+expected)

    def seed():
        from parameter_workspace_smoke import fixture
        from replenishment_plans import Repository, apply
        from store_parameter_import import base
        from holiday_scenes import save
        import warehouse_catalog as catalog

        catalogs={w:warehouse_fixture(root,w,win.job_day,80) for w in WAREHOUSES}
        for value in catalogs.values():
            win.catalog_repository.save(value)
            win.current_warehouse_adopted(value)
        data=fixture()
        data['catalogs']={w:catalog.metadata(c) for w,c in catalogs.items()}
        data['intake'].update(duplicates=0, products=None, catalogs=catalogs)
        win.work_repository.save_stores({key:base() for key in data['stores']})
        win.loaded_ok(data)
        plan=Repository(win.work_repository.path).save({'name':'演示日常补货',
            'config':base()['preset']['config'], 'parameter_fields':[],
            'stores':[{'code':key,'name':name} for key,name in data['stores'].items()]})
        apply(win,plan)
        save(win.work_repository.path,{'title':'演示活动','prep':win.job_day,'start':win.job_day,'end':win.job_day,
            'enabled':True,'lines':[{'store':'A','sku':'1001','pct':15,'basis':'neutral'}]})
        win.daily_desk.review.invalidate()
        return win.loaded,catalogs

    def exercise():
        try:
            for name in ('scheduled','aoxiang_workflows','jst_generator','timed_workbench'):
                getattr(win,name).timer.stop()
            win.scheduled.trigger_stop.set()
            if win.scheduled.trigger_thread:
                win.scheduled.trigger_thread.join(5)
            wait(lambda:not win.scheduled.reader,'隔离资料初始化')
            win.show_section(1)
            if mode=='large-text':
                from display_settings import apply
                apply({**app.reading_settings,'font':12})
            dpi=win.devicePixelRatioF()
            win.resize(*(round(int(n)/dpi) for n in viewport.split('x')))
            report['dpi']=dpi
            data, original=seed()
            win.navigate(0)
            controls=win.daily_desk.prepare.controls
            scroll=win.daily_desk.prepare.controls_scroll
            wait(lambda:controls.isVisible() and controls.preview_worker is None and
                 any('2 款' in item.original for item in controls.product_rows.values()),'右侧真实资料与动态数显示')
            report['pixels']=[round(win.width()*dpi),round(win.height()*dpi)]
            check(all(abs(actual-int(target))<=3 for actual,target in zip(report['pixels'],viewport.split('x'))),
                  '实测窗口像素符合场景')
            for control in [controls.refresh_all,*(actions['refresh'] for actions in controls.catalog_rows.values()),
                            *win.source_selectors.values()]:
                point=control.mapTo(scroll.viewport(),QPoint())
                name = control.accessibleName() or control.text()
                if mode == 'large-text' and point.y()+control.height()>scroll.viewport().height()+2:
                    scroll.ensureWidgetVisible(control, 0, 2)
                    app.processEvents()
                    point = control.mapTo(scroll.viewport(), QPoint())
                shown = (point.x(), point.y(), control.width(), control.height(),
                         scroll.viewport().width(), scroll.viewport().height())
                check(control.isVisible() and point.x()>=0 and point.y()>=0 and
                      point.x()+control.width()<=scroll.viewport().width()+2 and
                      point.y()+control.height()<=scroll.viewport().height()+2,
                      f'高频入口完整可达 {name} · {shown}')
            scroll.verticalScrollBar().setValue(0)
            before=win.next_btn.mapTo(win,QPoint())
            scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
            QTest.qWait(45)
            check(win.next_btn.isVisible() and win.next_btn.mapTo(win,QPoint())==before
                  and win.load_btn.isVisible(), '右栏独立滚动，检查文件与下一步位置固定')
            shot('02-右侧规则与底部按钮')
            scroll.verticalScrollBar().setValue(0)
            shot('01-默认数据准备')
            if mode!='workflow':
                report['passed']=True
                return

            hb,sd=WAREHOUSES
            # The fake component supplies progress and a warehouse failure. The normal
            # session, worker, collection loop and current-catalog publication are used.
            owner=win.catalog_sessions.session
            fake=WarehouseReplies(owner.folder)
            assert owner.client is None
            owner.factory=lambda folder:fake
            new={w:warehouse_fixture(root,w,win.job_day,120) for w in WAREHOUSES}

            def publish(service,batch,item,progress,cancel):
                warehouse=item['account']['warehouse']
                assert item['receipt']=={'fixture':True}
                catalog=new[warehouse]
                service.catalogs.save(catalog,expected_digest=item['expected_catalog_digest'])
                return {'warehouse':warehouse,'revision':catalog['revision']}

            import catalog_sync
            from new_product_sources import STATIC,DYNAMIC,load_manual_defaults
            with patch.object(catalog_sync.Adoptions,'apply',publish):
                data['intake']['frozen']=True
                win._calculation_input=data
                previous=copy.deepcopy(data['catalogs'])
                win._calculation_settings={'A':{'monthly_first_fill':win.source_context(original)}}
                scroll.ensureWidgetVisible(controls.refresh_all)
                click(controls.refresh_all)
                wait(lambda:len(fake.requests)==1,'一次点击直接发起原采集服务')
                check(fake.requests==[WAREHOUSES] and not controls.refresh_all.isEnabled(),
                      '单次调用双仓采集，运行时入口避免重复提交')
                shot('03-双仓刷新进行中')
                wait(lambda:win.worker is None and not controls.refresh_scope,'双仓采集回执到达')
                check(controls.catalog_rows[hb]['status'].original=='已刷新'
                      and controls.catalog_rows[sd]['status'].original=='刷新待核',
                      '部分失败独立显示，已成功仓保留成功')
                snapshots=win.catalog_repository.catalogs()
                check(snapshots[hb]['revision']==new[hb]['revision'] and snapshots[sd]['revision']==original[sd]['revision'],
                      '成功更新当前版本，失败仓保留原商品资料')
                check(data['catalogs']==previous and win._calculation_input is data and not win.input_dirty,
                      '已冻结的本批资料和检查状态保持')
                wait(lambda:controls.desk.review.catalogs_current is not None,'读回刷新后的当前版本')
                shot('04-分仓刷新结果')
                fake.fail.clear()
                click(controls.catalog_rows[sd]['refresh'])
                wait(lambda:win.worker is None and len(fake.requests)==2,'指定单仓直接刷新')
                check(fake.requests[-1]==(sd,) and controls.catalog_rows[sd]['status'].original=='已刷新',
                      '一次点击只刷新指定仓')
                fake.accounts[1]['enabled']=False
                click(controls.refresh_all)
                wait(lambda:win.worker is None and len(fake.requests)==3,'一仓停用时另一仓完成')
                check(fake.requests[-1]==(hb,) and controls.catalog_rows[sd]['status'].original=='连接待核'
                      and controls.catalog_rows[hb]['status'].original=='已刷新','停用仓的说明归属本仓，启用仓可刷新')

            def switch(warehouse, mode):
                combo=win.source_selectors[warehouse]
                scroll.ensureWidgetVisible(combo)
                combo.setFocus()
                QTest.keyClick(combo,Qt.Key.Key_Home if mode==STATIC else Qt.Key.Key_End)
            switch(sd,STATIC)
            check(load_manual_defaults(win.repository.folder)=={sd:STATIC}
                  and win.source_selectors[hb].currentData()==DYNAMIC,'直接选择静态，另一仓方案独立')
            switch(sd,DYNAMIC)
            switch(sd,STATIC)
            check(load_manual_defaults(win.repository.folder)[sd]==STATIC,'动态与静态可往返切换并保存')

            from openpyxl import Workbook
            xlsx=root/'演示运营清单.xlsx'
            with closing(Workbook()) as book:
                book.active.append(['商品编码','关注'])
                book.active.append(['1001','是'])
                book.active.append(['1002','否'])
                book.save(xlsx)

            def map_sheet():
                window=app.activeModalWidget()
                if window and window.objectName()=='focusMapping':
                    window.accept()
                elif isinstance(window,QMessageBox) and window.objectName()=='focusConfirm':
                    next(b for b in window.buttons() if b.text()=='确认采用静态清单').click()
                if win.offered_focus is None and not errors:
                    QTimer.singleShot(40,map_sheet)
            scroll.ensureWidgetVisible(win.focus_import_btn)
            with patch('import_ui.choose',return_value=[str(xlsx)]):
                click(win.focus_import_btn)
                QTimer.singleShot(40,map_sheet)
                wait(lambda:win.worker is None and win.offered_focus is not None,'直接导入并确认运营静态 Excel')
            wait(lambda:'演示运营清单' in controls.product_rows[sd].original,'显示真实静态名称及款数')
            check('1 款' in controls.product_rows[sd].original
                  and '完整版本' in controls.product_rows[sd].toolTip(),'静态清单款数和原版本可核对')
            shot('05-分仓独立新品来源')

            def open_button(control, title, filename, inspect=None):
                scroll.ensureWidgetVisible(control)
                def inspect_modal(window):
                    if inspect:
                        inspect(window)
                    shot(filename,window)
                    window.reject()
                dialog(lambda:click(control),title,inspect_modal)

            open_button(controls.view_products_button,'本次新品清单','06-本批新品留存')
            open_button(controls.priority_button,'必卖清单','07-各仓必卖清单',
                        lambda d:check(d.findChild(QComboBox).count()==3,'必卖清单可按两仓分别查看'))
            open_button(win.plan_btn,'补货计划','08-选择补货计划')
            open_button(win.scene_btn,'节假日','09-节假日与活动')
            check('演示活动' in controls.scene_note.original,'本批适用活动摘要来自真实场景')

            versions=win.catalog_repository.catalogs()
            def current_version_ready():
                shown = (controls.latest_catalogs() or {}).get(hb, {})
                return shown.get('revision') == versions[hb]['revision']
            wait(current_version_ready,'关闭活动窗口后右栏完成版本查询')
            with patch.object(QApplication, 'clipboard') as clipboard:
                controls.copy_version(hb,current=True)
                clipboard.return_value.setText.assert_called_once_with(versions[hb]['revision'])
                clipboard.reset_mock()
                controls.copy_version(hb,current=False)
                clipboard.return_value.setText.assert_called_once_with(previous[hb]['revision'])
            check(True,'当前版本和本批版本复制均使用完整原值')
            check(win.loaded is data and data['catalogs']==previous,'查询与切换完成后仍可继续原快照')
            report['quantities']={'original':{w:c['revision'] for w,c in original.items()},
                                  'latest':{w:c['revision'] for w,c in versions.items()}}
            report['requests']=fake.requests
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            shot('未通过-'+mode)
        finally:
            (root/(mode+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.job_dirty=False
            win._discard_close=True
            win.close()
            QTimer.singleShot(700,lambda:app.exit(0 if report['passed'] else 1))

    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(350,exercise)
