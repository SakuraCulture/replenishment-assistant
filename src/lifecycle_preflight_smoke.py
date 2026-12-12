"""Opt-in actual dialog acceptance, only on a marked isolated synthetic database."""
import hashlib, json, os, sqlite3, sys, threading, time, traceback
from contextlib import closing
from pathlib import Path
from PySide6.QtCore import Qt, QTimer, QEventLoop
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QTableView
from PySide6.QtTest import QTest


def facts(path):
    with closing(sqlite3.connect(path)) as db:
        names=[n for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {n:db.execute('SELECT * FROM "'+n+'"').fetchall() for n in names}


def start_smoke(app,win,args):
    from lifecycle_home_ui import LifecycleWidget
    from aoxiang_workflow_ui import QueueDialog
    from aoxiang_workflow_runner import Runner
    from version_info import diagnostic
    out=Path(args[0]).resolve(); mode=args[1]
    marker=json.loads((out/'synthetic.json').read_text('utf-8'))
    assert marker['synthetic'] and not marker['live_platform']
    assert Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()==out/'settings'
    # Isolated font caches need an explicit CJK font for readable screenshots.
    from PySide6.QtGui import QFont, QFontDatabase
    font=Path('C:/Windows/Fonts/msyh.ttc')
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font)); app.setFont(QFont('Microsoft YaHei',9))
    fixture=json.loads((out/'fixture.json').read_text('utf-8')); path=win.work_repository.path
    assert path.resolve()==out/'settings/workbench.sqlite3'
    manager=win.aoxiang_workflows; manager.timer.stop(); manager.stopping=True
    win.jst_generator.stopped=True; win.jst_generator.timer.stop()
    checks=[]; screenshots=[]; dialogs=[]; seen=[]; state={'error':None,'expected':None}; started=time.monotonic()
    def capture(widget,name):
        name=mode+'-'+name+'.png'; assert widget.grab().save(str(out/name)); screenshots.append(name)
    def automate():
        modal=QApplication.activeModalWidget()
        if modal is None or not state['expected']: return
        expected=state['expected']
        if expected=='excluded' and modal.windowTitle()=='未显示订单与原因':
            views=modal.findChildren(QTableView); assert views and views[0].model().rowCount()==1
            text=' '.join(str(views[0].model().index(0,c).data()) for c in range(views[0].model().columnCount()))
            seen.append(text); capture(modal,'excluded-reason'); state['expected']=None; modal.accept()
        elif expected in ('new-purchase','original-purchase') and modal.objectName()=='aoxiangPreviewScope' and not modal.busy:
            state['expected']=None
            try:
                assert modal.table.rowCount()==1
                if expected=='new-purchase':
                    assert len(modal.ready_heads)==1 and modal.prepare_btn.isEnabled()
                else:
                    assert not modal.ready_heads and not modal.prepare_btn.isEnabled()
                    assert modal.table.cellWidget(0,5).text()=='查看原采购'
                capture(modal,expected)
            except Exception:
                state['error']=traceback.format_exc()
            finally:
                modal.reject()
        elif expected=='reason' and isinstance(modal,QMessageBox):
            seen.append(modal.text()+'\n'+modal.informativeText()); capture(modal,'payment-reason-'+str(len(seen)))
            state['expected']=None; QTest.mouseClick(modal.button(QMessageBox.StandardButton.Ok),Qt.MouseButton.LeftButton)
    timer=QTimer(win); timer.setInterval(25); timer.timeout.connect(automate); timer.start()
    def wait(predicate,timeout=25):
        loop=QEventLoop(); watch=QTimer(); watch.setInterval(15); start=time.monotonic()
        watch.timeout.connect(lambda:loop.quit() if predicate() or time.monotonic()-start>timeout else None)
        watch.start(); loop.exec(); watch.stop(); assert predicate(),'Native UI wait timed out'
    def finish(error=None):
        report={'passed':error is None,'error':error,'mode':mode,'checks':checks,'screenshots':screenshots,'dialog_text':seen,
                'frozen_exe':bool(getattr(sys,'frozen',False)),'version':diagnostic(),'live_platform':False,
                'synthetic_input':True,'dialogs_not_stubbed':True,'elapsed_seconds':time.monotonic()-started}
        (out/(mode+'-report.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),'utf-8',newline='\n')
        timer.stop()
        for d in reversed(dialogs): d.close()
        win._large_io_dialog=None; win._discard_close=True; win.close(); QTimer.singleShot(100,lambda:app.exit(0 if error is None else 1))
    def purchase_receipt():
        import daily_batch
        from lifecycle_home_ui import StageDialog
        from PySide6.QtCore import QSignalBlocker
        before=facts(path)
        heads=fixture['heads']
        win.followup.start.clear();win.followup.end.clear()
        def page(stage,count):
            dialog=StageDialog(win.followup,stage,heads);dialogs.append(dialog)
            panel=dialog.panel
            blocker=QSignalBlocker(panel.status);panel.status.setCurrentText('待处理');del blocker
            dialog.show()
            wait(lambda:getattr(panel,'applied_request',None) is not None and panel.count==count)
            return panel
        payment=page('payment',8)
        assert {row['number'] for row in payment.records if row['status']==daily_batch.PURCHASE_BUILD}==set(fixture['need_purchase'])
        original,= [row for row in payment.records if row['status']==daily_batch.PURCHASE_REVIEW]
        assert original['number']==fixture['accepted'] and '已受理' in original['note']
        capture(payment,'payment-and-purchase')
        checks.append('7 张已付款山东仓单进入待建采购，河北同门店原任务独立显示采购待核对')
        for number,expected in ((fixture['need_purchase'][0],'new-purchase'),(fixture['accepted'],'original-purchase')):
            index=next(i for i,row in enumerate(payment.records) if row['number']==number)
            action=payment.table.cellWidget(index,2)
            assert action.isEnabled() and action.text()=='核对翱象采购'
            state['expected']=expected
            QTest.mouseClick(action,Qt.MouseButton.LeftButton)
            assert state['expected'] is None and state['error'] is None, state['error']
            wait(lambda:payment.reader.active is None and payment.reader.pending is None)
        checks.append('点击正常界面的核对翱象采购，未建单可准备预览，已受理单只提供原采购入口')
        receipt=page('receipt',1)
        bound,=receipt.records
        assert bound['number']==fixture['bound'] and bound['status']=='待收货'
        assert receipt.table.cellWidget(0,2).text()=='导入门店实际收货单'
        capture(receipt,'receipt-after-binding')
        checks.append('待收货列表只显示已唯一关联采购单的对照仓单')
        assert facts(path)==before
        checks.append('查询和打开核对范围均不改变签发、付款或实收业务记录')

    def bound_receipt_route():
        from history_ui import ArchiveDialog
        from lifecycle_home_ui import StageDialog
        before=facts(path)
        overview=win.followup
        overview.start.setText(fixture['day'])
        overview.end.setText(fixture['day'])
        win.show_section(3)
        wait(lambda:overview.table.isEnabled() and overview.count==2)
        assert overview.cards['待收货'].text()=='待收货\n0'
        assert all(h['next']!='receipt' for h in overview.records)
        capture(overview,'accepted')
        checks.append('只取得原任务受理回执时，订单跟踪待收货为 0 单')

        component=out/'settings/aoxiang/component-state/state.sqlite'
        po=fixture['po']
        with closing(sqlite3.connect(component)) as db, db:
            record=json.loads(db.execute('SELECT payload FROM purchase_creates WHERE id=?',(fixture['id'],)).fetchone()[0])
            record['binding']={'orderId':po,'status':'待提交'}
            db.execute('UPDATE purchase_creates SET state=?,platform_order=?,payload=? WHERE id=?',
                       ('BOUND',po,json.dumps(record,ensure_ascii=False),fixture['id']))
        manager.purchase_links_changed.emit()
        wait(lambda:overview.table.isEnabled() and overview.cards['待收货'].text()=='待收货\n1')
        row,=[i for i,h in enumerate(overview.records) if h['next']=='receipt']
        assert overview.records[row]['number']==fixture['linked']
        assert overview.records[1-row]['number']==fixture['other']
        assert overview.table.item(row,8).text()==po and overview.table.item(row,10).text()=='待收货'
        capture(overview,'linked')
        checks.append('平台采购单待提交且本机无确认付款，关联提交后总览自动转待收货，同店另一仓保持原进度')

        def inspect_dialog(widget, ready, check):
            errors=[]
            def inspect():
                dialog=QApplication.activeModalWidget()
                if not ready(dialog):return
                timer.stop()
                try:check(dialog)
                except Exception:errors.append(traceback.format_exc())
                finally:dialog.reject()
            def timeout():
                errors.append('等待订单界面超时')
                dialog=QApplication.activeModalWidget()
                if dialog:dialog.reject()
            timer=QTimer(win);timer.setInterval(30);timer.timeout.connect(inspect);timer.start()
            deadline=QTimer(win);deadline.setSingleShot(True);deadline.timeout.connect(timeout);deadline.start(20000)
            QTest.mouseClick(widget,Qt.MouseButton.LeftButton)
            deadline.stop()
            assert not timer.isActive() and not errors, errors

        def check_stage(dialog):
            panel=dialog.panel
            head,=panel.records
            assert head['number']==fixture['linked'] and not head['present']['receipt']
            assert panel.table.cellWidget(0,2).text()=='导入门店实际收货单'
            capture(dialog,'receipt-stage')
        inspect_dialog(overview.cards['待收货'],
                       lambda d:isinstance(d,StageDialog) and hasattr(d.panel,'applied_request'),check_stage)
        wait(lambda:overview.table.isEnabled())
        def check_detail(dialog):
            detail=dialog.children_views[1]
            assert detail.note.text().startswith('待收货') and po in detail.note.text()
            assert detail.ax_receipt.isEnabled()
            capture(dialog,'order-detail')
        inspect_dialog(overview.table.cellWidget(row,1),
                       lambda d:isinstance(d,ArchiveDialog) and 1 in d.children_views,check_detail)
        assert facts(path)==before
        checks.append('从待收货卡片和订单详情进入原仓单，原采购单可查看，业务库没有写入付款或实收')

    def execute():
        try:
            if mode=='bound-receipt-route':
                bound_receipt_route()
                finish()
                return
            if mode=='purchase-receipt':
                purchase_receipt()
                finish()
                return
            before=facts(path)
            page=LifecycleWidget(win,'operations'); dialogs.append(page)
            page.resize(1250,650); page.show(); page.status.setCurrentText('本环节全部'); page.query()
            wait(lambda:not page.bar.isVisible() and page.table.isEnabled() and page.count==12)
            assert len(page.records)==12 and len(page.excluded_records)==1
            assert '13' in page.note.text() and '12' in page.note.text() and page.excluded_btn.isEnabled()
            capture(page,'counts'); checks.append('Actual lifecycle page distinguishes 13 total / 12 filtered / 1 excluded')
            state['expected']='excluded'; QTest.mouseClick(page.excluded_btn,Qt.MouseButton.LeftButton)
            assert state['expected'] is None and any('S12' in s for s in seen)
            checks.append('Actual searchable excluded-order dialog names the order and its stage reason')
            page.close()
            if mode=='exercise':
                selected=fixture['heads'][:8]
                job=manager.store.prepare(selected,payments={h['number']:h.get('selected_payment') for h in selected})
                class NoPlatformClient:
                    def __init__(self): self.calls=[]
                    def request(self,action,**kw):
                        self.calls.append(action); raise AssertionError('Unexpected component request: '+action)
                client=NoPlatformClient()
                Runner(manager.store,client,out/'no-component',path,cancel=threading.Event(),delay=0).run(job['id'])
                job=manager.store.get(job['id'])
                assert job['state']=='COMPLETED_WITH_ERRORS' and all(i['state']=='REVIEW' for i in job['items'])
                assert not client.calls
                assert {i['error']['code'] for i in job['items']} == {'PAYMENT_MISSING','PAYMENT_PENDING','PAYMENT_SELECTION_CHANGED'}
                (out/'job-id.json').write_text(json.dumps({'id':job['id']}),'utf-8',newline='\n')
                checks.append('Actual Runner rejects 8 local-invalid payments with 0 identity/template/purchase requests')
            else:
                job=manager.store.get(json.loads((out/'job-id.json').read_text('utf-8'))['id'])
                assert all(i['state']=='REVIEW' and not i.get('package') for i in job['items'])
                checks.append('Actual EXE reopen retains review states and original detailed causes')
            queue=QueueDialog(win,manager,job['id']); dialogs.append(queue); queue.show(); queue.refresh()
            assert queue.current and len(queue.current['items'])==8
            for n,expected in ((0,'付款'),(1,'核对'),(2,'已选付款版本已变化')):
                queue.table.setCurrentCell(n,0); queue.detail_controls(); assert queue.reason_btn.isEnabled()
                state['expected']='reason'; QTest.mouseClick(queue.reason_btn,Qt.MouseButton.LeftButton)
                assert state['expected'] is None and expected in seen[-1],seen[-1]
            checks.append('Actual reason dialogs distinguish missing, pending and superseded payment versions')
            capture(queue,'queue'); assert facts(path)==before
            checks.append('Queries, preflight and review dialogs leave signed and lifecycle business tables unchanged')
            finish()
        except Exception: finish(traceback.format_exc())
    QTimer.singleShot(180,execute)
