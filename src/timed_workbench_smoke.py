"""Isolated Windows UI acceptance of the common timed plan and dispatch."""
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import traceback

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest

from joint_export_smoke import isolated,press,write


def exercise(app,win,root):
    from replenishment_plans import Repository
    from scheduled_replenishment import TZ
    from store_parameter_import import base
    from timed_task_plan_ui import ScheduleEditor,TaskSettings
    from timed_workbench_ui import PlanEditor

    manager=win.timed_workbench
    scheduled=win.scheduled
    scheduled.trigger_stop.set()
    if scheduled.trigger_thread:
        scheduled.trigger_thread.join()
    manager.timer.stop()
    clock=[datetime(2026,11,30,6,29,tzinfo=TZ)]
    scheduled.repo.clock=scheduled.dispatch.clock=scheduled.dispatch.plans.clock=manager.repo.clock=lambda:clock[0]
    repository=Repository(win.work_repository.path)
    presets=[repository.save({'name':name,'stores':[{'code':code,'name':code} for code in codes],
                              'config':base()['preset']['config'],'parameter_fields':[]})
             for name,codes in [('周一预案',['A']),('周二预案',['B','C'])]]
    window=manager.open()
    assert window.tabs.tabText(window.tabs.currentIndex())=='执行计划'
    panel=window.plan_panel
    errors=[]
    seen=set()
    checked_preview=[]
    report_name='门店缺货率日报（经营版）'

    def groups(view):
        result=[]
        for row in range(view.rowCount()):
            if view.columnSpan(row,0)==view.columnCount():
                result.append((view.item(row,0).text(),[]))
            else:
                result[-1][1].append([view.item(row,col).text() for col in range(view.columnCount())])
        return result

    def configure():
        modal=app.activeModalWidget()
        try:
            if isinstance(modal,ScheduleEditor) and 'plan' not in seen:
                seen.add('plan')
                modal.name.setText('工作台验收')
                modal.days[0].setChecked(True);modal.days[1].setChecked(True)
                for day in modal.days[2:]:day.setChecked(False)
                modal.add_selector.setCurrentIndex(modal.add_selector.findData('stockout'))
                QTimer.singleShot(40,configure)
                press(modal,'添加任务')
                modal.add_selector.setCurrentIndex(modal.add_selector.findData('restock'))
                QTimer.singleShot(40,configure)
                press(modal,'添加任务')
                modal.list.setCurrentRow(1)
                press(modal,'上移')
                modal.start.setCurrentIndex(0)
                modal.add_selector.setCurrentIndex(modal.add_selector.findData('report'))
                QTimer.singleShot(40,configure)
                press(modal,'添加任务')
                contents=groups(modal.preview)
                assert [head for head,_ in contents]==[day+' 06:30 开始排队' for day in
                                                       ('11-30','12-01','12-07')],contents
                expected=['1. 日常补货','2. 缺货率','3. '+report_name]
                for _, rows in contents:
                    assert [row[0] for row in rows]==expected,rows
                    assert all('06:30' not in ' '.join(row) for row in rows),rows
                    assert '默认仓资料' in rows[0][2] and '静态新品清单' in rows[0][2],rows
                    assert '所选仓账号' in rows[1][2] and '日报资料' in rows[2][2],rows
                    assert all(row[3]=='暂无相近记录' for row in rows),rows
                    assert [row[4] for row in rows]==['关闭','已开启','关闭'],rows
                assert [rows[0][1] for _,rows in contents]==['周一预案 · 1 店','周二预案 · 2 店','周一预案 · 1 店'],contents
                assert [rows[2][1] for _,rows in contents]==['业务日 11-29','业务日 11-30','业务日 12-06'],contents
                modal.start.setCurrentIndex(1)
                modal.list.item(2).setCheckState(Qt.CheckState.Unchecked)
                assert all([row[0] for row in rows]==['1. 缺货率'] for _,rows in groups(modal.preview))
                assert len(groups(modal.preview))==3
                modal.list.item(2).setCheckState(Qt.CheckState.Checked)
                modal.start.setCurrentIndex(0)
                assert groups(modal.preview)==contents
                checked_preview.extend(contents)
                modal.grab().save(str(root/'任务清单与预览.png'))
                press(modal,'保存并启用')
            elif isinstance(modal,TaskSettings):
                if modal.task['kind']=='stockout':
                    modal.mode.setCurrentIndex(modal.mode.findData('warehouse'))
                    modal.retry.setChecked(True)
                else:
                    assert modal.automatic_lanes.isChecked() and modal.workers.value()==4 and not modal.workers.isEnabled()
                    modal.grab().save(str(root/'新任务自动.png'))
                    for selector,preset in zip(modal.days,presets):
                        selector.setCurrentIndex(selector.findData(preset['id']))
                    modal.catalog_source.setCurrentIndex(modal.catalog_source.findData('default'))
                    source=modal.new_product['河北仓']
                    source.setCurrentIndex(source.findData('static'))
                press(modal,'确定')
            elif isinstance(modal,PlanEditor):
                modal.name.setText(report_name)
                modal.rule.setCurrentIndex(modal.rule.findData('yesterday'))
                modal.folder.setText(str(root))
                press(modal,'采用报表设置')
        except Exception:
            errors.append(traceback.format_exc())
            if modal:modal.reject()

    timer=QTimer(win);timer.setInterval(20);timer.timeout.connect(configure);timer.start()
    try:
        press(panel,'新建计划')
    finally:
        timer.stop()
    assert not errors,errors
    plans=scheduled.dispatch.plans.specs()
    assert len(plans)==1 and [task['kind'] for task in plans[0]['tasks']]==['restock','stockout','report'] and plans[0]['tasks'][1]['retry']
    assert len(checked_preview)==3 and groups(panel.preview)==checked_preview
    window.grab().save(str(root/'执行计划.png'))
    clock[0]+=timedelta(minutes=1)
    with patch.object(scheduled,'poll'):
        scheduled.dispatch.plans.due()
        scheduled.dispatch.recover_and_handoff(manager.repo)
        with patch.object(scheduled.dispatch,'prepare_restock',side_effect=ValueError('缺山东仓当天资料')), \
             patch.object(scheduled.dispatch,'prepare_stockout',return_value={}):
            ready=scheduled.dispatch.ready(manager.repo,manager.backend,None)
        assert ready and ready[0]=='stockout' and not ready[-1]
        held=scheduled.repo.list(limit=5)['items'][0]
        assert held['epoch']==0 and held['state']=='WAITING' and '缺山东仓' in held['message']
        queue=scheduled.dispatch.queue
        claim=queue.claim(clock[0],rid=ready[1]['id'])
        queue.finish(claim['id'],claim['epoch'],'PARTIAL','受控采集失败')
        clock[0]+=timedelta(days=1)
        scheduled.dispatch.plans.due()
        scheduled.dispatch.recover_and_handoff(manager.repo)
        with patch.object(scheduled.dispatch,'prepare_restock',return_value={}), \
             patch.object(scheduled.dispatch,'prepare_stockout',return_value={}):
            pending=scheduled.dispatch.ready(manager.repo,manager.backend,None)
        assert pending[0]=='restock' and not pending[-1]
        restocks=sorted(scheduled.repo.list(limit=5)['items'],key=lambda row:row['planned_day'])
        assert [len(row['schedule']['stores']) for row in restocks]==[1,2]
        assert all(r['schedule']['workers']==4 and r['schedule']['automatic_lanes'] is True for r in restocks)
        from timed_task_dispatch import Dispatch
        restarted=Dispatch(scheduled.repo)
        restarted.plans.due()
        restarted.recover_and_handoff(manager.repo)
        assert [row['id'] for row in sorted(scheduled.repo.list(limit=5)['items'],key=lambda row:row['planned_day'])]==[r['id'] for r in restocks]
        window.tabs.setCurrentIndex(2)
        window.refresh_collections()
        QTest.qWait(70)
        window.grab().save(str(root/'前置等待与待补跑.png'))
    return {'计划':plans[0]['name'],'周一与周二':[len(row['schedule']['stores']) for row in restocks],
            '分轮预览':checked_preview,
            '等待先于认领':{'id':held['id'],'epoch':held['epoch'],'message':held['message']},
            '待补跑原号':claim['id'],'正常作业优先':pending[1]['id'],
            '重开后原编号':[row['id'] for row in restocks],'platform_requests':0}



def layer_exercise(win,root):
    """Resume a retained warehouse receipt through the actual hub worker, with no live transport."""
    import threading
    from openpyxl import Workbook
    from joint_export_smoke import wait
    from stockout_common import file_hash,now,today
    from stockout_facts import load_store
    from stockout_hub_service import Journal,children,create,preview
    from stockout_repository import Repository
    from stockout_task import Bridge
    from warehouse_stockout import load_master

    data=win.repository.folder
    date,observed=today(),now()
    stores=Repository(data)
    stores.initialize()
    stores.save_settings({'stores':[{'code':'FIXED','name':'验收门店'}],
                          'routes':{'FIXED':{'primary':'河北仓','secondary':None}},'profile':None})
    journal=Journal(data)
    original=create(journal,preview(data,'store',[]))
    children(journal,original)
    prior=original['store_run']
    stores.change(prior,external={'hub_owner':original['id'],'catalogs_pending':True})
    def workbook(name,header,body):
        path=root/(name+'.xlsx')
        book=Workbook()
        book.active.append(header)
        book.active.append(body)
        book.save(path);book.close()
        return path
    raw=workbook('门店留存原件',['仓库/门店编码','商品编码','月销','可用库存'],['FIXED','QA01',8,0])
    sha=file_hash(raw)
    snapshot=load_store(stores,prior,'FIXED',raw,observed=observed,expected=sha,expected_rows=1,cancel=threading.Event())
    assert stores.publish(prior)['state']=='PARTIAL'
    journal.change(original['id'],state='PARTIAL',errors={'store':'门店原件已齐，等河北仓'},waits={})
    with stores.connect() as db:
        assert tuple(db.execute('SELECT source FROM facts WHERE snapshot=?',(snapshot,)).fetchone())==('pending',)

    warehouse_file=workbook('河北仓留存原件',['商品编码','商品名称','分类','基本售价','出库箱规',
                            '商品状态','可用数','虚拟分类','商品标签'],['QA01','验收商品','饮品',2,1,'启用',5,'',''])
    master_sha=file_hash(warehouse_file)
    master=create(journal,preview(data,'warehouse',['河北仓']))
    _,warehouse=children(journal,master)
    load_master(warehouse,warehouse_file,'河北仓',run=master['warehouse_run'],observed=observed,
                expected=master_sha,expected_rows=1)
    warehouse.publish(master['warehouse_run'],'河北仓')
    journal.change(master['id'],state='REVIEW',catalogs={'河北仓':master_sha},
                   external={'catalogs_frozen':True,
                             'catalog_sources':{'河北仓':{'source_sha256':master_sha,'batch':'frozen-batch',
                                                         'item':'frozen-item','account':'fixture-binding','observed':observed}},
                             'catalog_validation':{'河北仓':{'source_sha256':master_sha,'raw_rows':1,
                                                            'rows':1,'quarantined':{}}}})
    def forbidden(*args,**kwargs):
        raise AssertionError('回放禁止平台操作')
    hub=win.stockout_hub
    with patch.object(Bridge,'request',side_effect=forbidden):
        hub.enter()
        wait(lambda:hub.page and hub.page.runs.findData(master['id'])>=0 and not hub.worker)
        page=hub.page
        page.runs.setCurrentIndex(page.runs.findData(master['id']))
        press(page,'继续原作业')
        wait(lambda:not hub.worker and not hub.queued and journal.run(master['id'])['state']=='COMPLETE')
        amended=journal.run(original['id'])
        page.runs.setCurrentIndex(page.runs.findData(original['id']))
        amended_snapshot=stores.run(amended['store_run'])['stores'][0]['snapshot']
        with stores.connect() as db:
            rows=[tuple(row) for row in db.execute('SELECT source,warehouse FROM facts WHERE snapshot=?',(amended_snapshot,))]
            original_sha=db.execute('SELECT source_sha FROM store_snapshots WHERE id=?',(amended_snapshot,)).fetchone()[0]
        assert rows==[('center','河北仓')] and original_sha==sha
        assert amended['layer_status']['layered']==1 and amended['state']=='COMPLETE'
        QTest.qWait(60)
        page.grab().save(str(root/'门店同日补分层.png'))
    return {'day':date,'hub_original':original['id'],'store_snapshot_before':snapshot,
            'store_snapshot_after':amended_snapshot,'原件SHA256':sha,'仓资料SHA256':master_sha,
            '归属前':'归属待核','归属后':rows[0][1],'覆盖':amended['layer_status'],'platform_requests':0}

def order_report_exercise(app, win, root, *, reopen=False):
    import json
    from contextlib import closing

    from openpyxl import load_workbook
    from PySide6.QtCore import QDate

    from joint_export_smoke import wait
    from scheduled_replenishment import TZ
    from timed_exports import ORDER_REPORTS, sha256
    from timed_task_plan_ui import ScheduleEditor, scope_text
    from timed_workbench_ui import PlanEditor, ReportStorePicker

    manager = win.timed_workbench
    scheduled = win.scheduled
    scheduled.trigger_stop.set()
    if scheduled.trigger_thread:
        scheduled.trigger_thread.join()
    manager.timer.stop()
    fixture = json.loads((root/'fixture.json').read_text('utf-8'))
    day = fixture['day']
    head = fixture['head']
    slot = datetime.fromisoformat(day).replace(tzinfo=TZ) + timedelta(days=1, hours=6, minutes=30)
    clock = [slot - timedelta(minutes=1)]
    scheduled.repo.clock = scheduled.dispatch.clock = scheduled.dispatch.plans.clock = manager.repo.clock = lambda: clock[0]
    kinds = ('analysis', 'analysis_detail')
    window = manager.open()
    if not reopen:
        created, errors = [], []

        def configure():
            modal = app.activeModalWidget()
            try:
                if isinstance(modal, ScheduleEditor) and not created:
                    created.append(modal)
                    modal.name.setText('定时经营报表验收')
                    modal.kind.setCurrentIndex(modal.kind.findData('once'))
                    modal.date.setDate(QDate(slot.year, slot.month, slot.day))
                    modal.add_selector.setCurrentIndex(modal.add_selector.findData('report'))
                    for _ in kinds:
                        QTimer.singleShot(40, configure)
                        press(modal, '添加任务')
                    assert [task['spec']['type'] for task in modal.tasks] == list(kinds)
                    assert all('1 店 · 河北仓' in scope_text(task, slot) for task in modal.tasks)
                    assert modal.preview.rowCount() == 3
                    assert '已签发仓单' in modal.preview.item(1, 2).text()
                    assert modal.grab().save(str(root/'经营报表计划.png'))
                    press(modal, '保存并启用')
                elif isinstance(modal, PlanEditor):
                    kind = kinds[len(created)-1]
                    created.append(modal)
                    assert set(ORDER_REPORTS).issubset(modal.kind.itemData(i) for i in range(modal.kind.count()))
                    modal.kind.setCurrentIndex(modal.kind.findData(kind))
                    assert modal.name.text() == ORDER_REPORTS[kind]
                    modal.rule.setCurrentIndex(modal.rule.findData('yesterday'))
                    choosing = True

                    def choose_from_list():
                        if not choosing:
                            return
                        picker = app.activeModalWidget()
                        if not isinstance(picker, ReportStorePicker):
                            QTimer.singleShot(30, choose_from_list)
                            return
                        try:
                            picker.search.setText(head['name'])
                            visible = [item for item in picker.items if not item.isHidden()]
                            assert [item.data(Qt.ItemDataRole.UserRole) for item in visible]==[head['store']]
                            press(picker, '勾选当前筛选')
                            picker.search.setText('搜索不到的门店')
                            assert picker.checked()==[head['store']] and not picker.select_filtered.isEnabled()
                            picker.search.clear()
                            assert picker.grab().save(str(root/'报表门店选择.png'))
                            press(picker, '采用所选门店')
                        except Exception:
                            errors.append(traceback.format_exc())
                            picker.reject()

                    try:
                        QTimer.singleShot(30, choose_from_list)
                        press(modal, '选择门店')
                    finally:
                        choosing = False
                    assert modal.report_store_codes==[head['store']]
                    assert modal.report_store_summary.text()=='已选 1 家门店'
                    modal.report_warehouse.setCurrentIndex(modal.report_warehouse.findData(head['warehouse']))
                    modal.report_lifecycle.setCurrentIndex(modal.report_lifecycle.findData('payment'))
                    modal.folder.setText(str(root/'exports'))
                    press(modal, '采用报表设置')
            except Exception:
                errors.append(traceback.format_exc())
                if modal:
                    modal.reject()

        timer = QTimer(win)
        timer.setInterval(25)
        timer.timeout.connect(configure)
        timer.start()
        try:
            press(window.plan_panel, '新建计划')
        finally:
            timer.stop()
        assert not errors, errors
        assert len(created) == 3 and not manager.repo.runs()
        window.tabs.setCurrentIndex(0)
    clock[0] = slot + timedelta(minutes=int(reopen))
    scheduled.dispatch.plans.due()

    def receipt_ready():
        scheduled.poll()
        runs = manager.repo.runs()
        return len(runs) == 2 and all(run['state']=='COMPLETE' for run in runs) and not manager.worker

    wait(receipt_ready, timeout=45)
    window.tabs.setCurrentIndex(0)
    window.refresh()
    files = {}
    runs = {run['plan']['type']: run for run in manager.repo.runs()}
    for kind, index in zip(kinds, range(len(kinds))):
        run = runs[kind]
        actual, receipt = manager.repo.inspect(run['id'])
        assert actual['dates']==[day,day] and actual['requested_by']=='timer'
        assert actual['plan']['_dispatch']['order']==index
        assert actual['frozen']['query']['lifecycle_from']=='payment'
        assert actual['plan']['scope']['query']['stores']==actual['frozen']['query']['stores']==[head['store']]
        assert [h['number'] for h in actual['frozen']['heads']]==[head['number']]
        file = Path(receipt['path'])
        assert file.name.startswith(ORDER_REPORTS[kind]+'_') and sha256(file)==receipt['sha256']
        with closing(load_workbook(file, read_only=True, data_only=True)) as book:
            if kind=='analysis':
                assert book.sheetnames==['SKU种类','商品货值','商品数量','仓库分配与履约']
                sheet = book['商品数量']
                assert (sheet['B17'].value, sheet['AA17'].value, sheet['AB17'].value, sheet['W17'].value)==(head['number'],5,3,.6)
            else:
                assert book.sheetnames==['SKU完整明细','淘汰品剔除明细','仓库分配与履约']
                assert (book['SKU完整明细']['A8'].value, book['SKU完整明细']['T8'].value)==(head['number'],.6)
                assert [book['淘汰品剔除明细'][cell].value for cell in ('E4','G4','I4')]==['0091','是',7]
        files[kind] = {'run':run['id'],'output':file.name,'sha256':receipt['sha256'],
                       'snapshot_id':actual['frozen']['snapshot_id'],'epoch':actual['epoch']}
    assert len(list((root/'exports').glob('*.xlsx')))==2
    receipt_path = root/'定时经营报表回执.json'
    if reopen:
        assert files == json.loads(receipt_path.read_text('utf-8'))
    else:
        write(receipt_path, files)
        wait(lambda:window.runs.rowCount()==2)
        assert window.grab().save(str(root/'定时经营报表成品.png'))
        window.close()
        win.show_section(3)
        analytics = win.analytics
        win.tracking_tabs.setCurrentWidget(analytics)
        analytics.start.setText(day)
        analytics.end.setText(day)
        analytics.stores.setText(head['store'])
        analytics.warehouse.setCurrentText(head['warehouse'])
        press(analytics, '查询')
        wait(lambda:analytics.worker is None and analytics.report is not None)
        analytics.export_kind.setCurrentIndex(analytics.export_kind.findData('analysis_detail'))
        analytics.selected = {head['number']}
        analytics.controls()
        seen = []

        def verify_shortcut():
            modal = app.activeModalWidget()
            if isinstance(modal, PlanEditor):
                seen.append((modal.kind.currentData(), modal.report_store_codes,
                             modal.report_warehouse.currentData(), modal.rule.currentData(),
                             modal.rule.isEnabled(), modal.choose_stores.isEnabled(), modal.scope.get('orders')))
                modal.reject()

        QTimer.singleShot(40, verify_shortcut)
        press(analytics, '设为定时导出')
        assert seen==[('analysis_detail',[head['store']],head['warehouse'],'fixed',False,False,[head['number']])],seen
    return {'business_day':day,'slot':slot.isoformat(),'files':files,'reopened':reopen,'platform_requests':0}


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    isolated(win,root)
    def run():
        from version_info import diagnostic
        output={'passed':False,'frozen':bool(getattr(sys,'frozen',False)),'version':diagnostic()}
        mode = args[1] if len(args)>1 else ''
        suffix = '-reopen' if mode == 'order-report-reopen' else ''
        try:
            if mode in ('order-report', 'order-report-reopen'):
                actual = order_report_exercise(app,win,root,reopen=bool(suffix))
            else:
                actual=exercise(app,win,root)
                actual['late_warehouse']=layer_exercise(win,root)
            output.update(passed=True,actual=actual)
        except Exception:
            output.update(passed=False,error=traceback.format_exc())
        finally:
            write(root/f'report{suffix}.json',output)
            win.job_dirty=False;win._discard_close=True;win.close()
            QTimer.singleShot(300,lambda:app.exit(0 if output['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(300,run)
