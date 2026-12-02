"""Opt-in native Qt acceptance on a newly created synthetic database only."""
import copy,json,sys,time,traceback
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QTimer,QEventLoop,Qt
from version_info import diagnostic

def start_smoke(app,win,args):
    if args[1:]==['aliases']:
        start_alias_smoke(app,win,Path(args[0]).resolve())
        return
    if args[1:]==['scope-91']:
        start_scoped_smoke(app,win,Path(args[0]).resolve())
        return
    out=Path(args[0]);checks=[];dialog=None
    def require(ok,title):
        if not ok:raise AssertionError(title)
        checks.append(title)
    def wait(fn):
        loop=QEventLoop();timer=QTimer();start=time.monotonic()
        timer.timeout.connect(lambda:loop.quit() if fn() or time.monotonic()-start>60 else None);timer.start(20);loop.exec();timer.stop()
        if not fn():raise AssertionError('等待隔离Qt任务超时')
    def execute():
        nonlocal dialog
        try:
            require('payment_matching' not in sys.modules,'启动未加载付款识别能力或扫描识别索引')
            path=win.work_repository.path;require(path.resolve()==(out/'settings/workbench.sqlite3').resolve(),'仅使用本轮隔离数据库')
            wait(lambda:win.jst_generator.worker is None);win.jst_generator.stopped=True
            import payment_matching as matching,order_lifecycle as lc
            from lifecycle_batch_ui import BatchImport
            from runtime_support import Cancelled
            from aoxiang_workflows import Workflows
            from aoxiang_receipt_scope import assess
            f=json.loads((out/'matching-fixture.json').read_text('utf-8'))
            # Verify the frozen matching function itself, including conflicting
            # auxiliary data that formerly rejected an exact product code.
            head={**f['head'],'products':{'SKU':{},'OTHER':{}}}
            order={'digest':head['digest'],'payload':{'result':{'rows':[
                {'E':'SKU','F':'SKU-BARCODE','AU':head['warehouse']},
                {'E':'OTHER','F':'CONFLICTING-AUX','AU':head['warehouse']}]}}}
            rows=[{'adapter':'paid_order','sku':'SKU','source_order':{'内部订单号':'J-SKU','辅助码':'CONFLICTING-AUX'}}]
            with patch('warehouse_execution.get_order',return_value=order):
                lc.match_payment_rows(path,head,rows)
                require(rows[0]['sku']=='SKU' and rows[0]['matching_basis']=='商品编码精确匹配','商品编码准确时，辅助码指向其他条码不拦截')
                rows[0]['sku']='UNKNOWN';rows[0]['source_order']['辅助码']='SKU-BARCODE'
                lc.match_payment_rows(path,head,rows)
                require(rows[0]['sku']=='UNKNOWN' and rows[0]['matching_basis']=='清单外商品，需确认','辅助码不能将未知商品编码改成签发商品')
            dialog=BatchImport(win,win,'payment');dialog.show();dialog.add_paths([f['payment']])
            require(dialog.read_ready and len(dialog.documents)==1 and dialog.source_company.currentData() is None,'默认自动模式完整读取付款表，无需选择来源企业')
            require(dialog.targets[0].currentData()['number']==f['head']['number'],'未选择企业或目标单即完整识别原仓单')
            dialog.match_more.setChecked(True);dialog.match_from.setText('2099-01-01');dialog.filter_candidates()
            require(dialog.targets[0].currentData()['number']==f['head']['number'],'日期筛选保留已识别原单，唯一性不受窄日期影响')
            dialog.expand_candidates();app.processEvents();dialog.grab().save(str(out/'付款识别.png'))
            dialog.preview_btn.click()
            require(dialog.pages.currentIndex()>0 and not dialog.review.save.isEnabled(),'付款完整范围预览须人工确认才允许保存')
            dialog.review.grab().save(str(out/'付款核对.png'));dialog.review.complete.setChecked(True);dialog.review.extra_ack.setChecked(True);dialog.review.save.click()
            require(bool(dialog.receipt) and dialog.receipt[0]['changed'],'实际界面保存付款和内部单号对应')
            index=matching.build(path);result=matching.analyze(path,dialog.documents[0],index)
            require(result['automatic'],'重复导入自动识别原订单，无需来源企业')
            plan=matching.prepare(path,dialog.documents,None,index,None);require(not lc.commit(path,plan)[0]['changed'],'相同付款重导不增加付款版本')
            for case in f.get('automatic_cases',[]):
                probe=BatchImport(win,win,'payment');probe.show();probe.add_paths([case['path']])
                require(probe.read_ready and len(probe.documents)==1,'场景完整读取：'+case['name'])
                chosen=probe.targets[0].currentData()
                require((chosen['number'] if chosen else None)==case['expected_number'],'无需选择来源及订单：'+case['name'])
                if case.get('reason'):require(case['reason'] in probe.table.item(0,6).text(),'明确解释：'+case['name'])
                if case.get('screenshot'):app.processEvents();probe.grab().save(str(out/case['screenshot']))
                probe.close();probe.deleteLater()
            saved=lc.snapshot(path,f['head'])['documents']['payment'];basis={k:f['head'][k] for k in ('number','store','warehouse','oid','revision')};basis.update(paymentVersion=saved['version'],paymentDigest=saved['digest'])
            record={'id':'OFFLINE-PO','state':'BOUND','basis':basis,'target':{'displayName':'隔离合成门店'},'binding':{'orderId':'PO-OFFLINE','status':'待提交'}}
            store=Workflows(path.parent/'aoxiang',business_path=path);store.configure_schedules([record],5,True);store.observe_schedule(record['id'],{'state':'VOIDED','terminal':True,'terminalKind':'VOIDED','summary':{'status':'已作废','observedAt':'2026-11-08T00:00:00Z'}})
            schedule=store.schedule(record['id']);require(not schedule['enabled'] and not schedule['final_pending'] and not lc.snapshot(path,f['head'])['present']['receipt'],'作废停轮询，无最终实收待办，不写收货0')
            wrong=copy.deepcopy(record);wrong['id']='old';wrong['basis']['oid']='deleted-original'
            require(not assess(path,[wrong])['old']['eligible'],'失效本地原身份不能按同号现订单进入同步')
            from aoxiang_workflow_ui import ReceiptSelection
            void=copy.deepcopy(record);void['id']='void-local';void['binding']['orderId']='PO-VOID'
            class Client:
                running=False
                def __init__(self,*_):pass
                def start(self):self.running=True
                def close(self,timeout=10):self.running=False;return True
                def request(self,action,**kwargs):
                    if action=='purchase.list':return {'total':3,'items':[record,wrong,void]}
                    if action=='receipt.list':return {'total':1,'items':[{'id':void['id'],'state':'VOIDED','terminal':True,'summary':{'status':'已作废'}}]}
                    raise AssertionError('禁止平台动作：'+action)
            host=SimpleNamespace(repository=win.repository,work_repository=win.work_repository,aoxiang_workflows=SimpleNamespace(store=store,gate=win.aoxiang_workflows.gate,client_factory=None))
            selection=ReceiptSelection(win,host,[f['head']],client_factory=Client);selection.show();wait(lambda:selection.worker is None and len(selection.records)==1)
            require(selection.records[0]['id']==record['id'],'本批同步正常池排除失效原身份及作废采购单')
            selection.history_view.setChecked(True);wait(lambda:selection.worker is None and len(selection.records)==3);selection.select_visible()
            require([r['id'] for r in selection.selected()]==[record['id']],'历史只读记录不能勾选执行；未选采购不被带入')
            selection.grab().save(str(out/'同步历史只读.png'));selection.close();wait(lambda:selection._close_done);selection.deleteLater()
            if f.get('feedback_case'):
                from PySide6.QtWidgets import QMessageBox,QApplication
                dialog.deleteLater();dialog=BatchImport(win,win,'payment');dialog.show();dialog.add_paths([f['feedback_case']['file']])
                require(dialog.targets[0].currentData() is None,'不同商品金额不强行自动认单，保留人工整单关联')
                boxes=[];answer=QTimer();answer.setInterval(20)
                def dismiss():
                    box=QApplication.activeModalWidget()
                    if isinstance(box,QMessageBox):
                        boxes.append(box.detailedText());box.grab().save(str(out/'付款核对失败完整原因.png'));box.accept();answer.stop()
                answer.timeout.connect(dismiss);answer.start();dialog.preview_btn.click();answer.stop()
                require(len(boxes)==1 and '店铺名称对应多个订单' in boxes[0] and '请选择业务日期和仓单' in boxes[0] and dialog.pages.currentIndex()==0,'多候选未选时弹出具体原因，文件和目标选择界面仍保留')
                head=f['head'];combo=dialog.targets[0]
                combo.setCurrentIndex(next(i for i in range(combo.count()) if combo.itemData(i) and combo.itemData(i)['number']==head['number']))
                signed_before=lc.repository(path).get(head['day'],head['store'],head['revision'],view='export')['digest']
                other_before=lc.snapshot(path,lc.current_targets(path)[-1])['documents']['payment']
                dialog.preview_btn.click()
                require(dialog.pages.currentIndex()>0 and dialog.review.extra_ack.isVisible(),'手动指定整张仓单后可核对，SKU旧仓归属不拦截；清单外事实仍明确展示')
                dialog.grab().save(str(out/'手动整单关联可保存.png'));dialog.review.complete.setChecked(True);dialog.review.extra_ack.setChecked(True);dialog.review.save.click()
                payload=lc.snapshot(path,head)['documents']['payment']['payload'];raw=payload['raw_rows'][0]
                require(raw['sku']==f['feedback_case']['sku'] and raw['amount']=='123.45','保存实际付款商品及金额，不按旧仓改写或丢弃')
                require(lc.repository(path).get(head['day'],head['store'],head['revision'],view='export')['digest']==signed_before and lc.snapshot(path,lc.current_targets(path)[-1])['documents']['payment']==other_before,'签发快照及未选订单付款内容不变')
            dialog.deleteLater();dialog=BatchImport(win,win,'payment');dialog.show();dialog.add_paths([f['payment']])
            with patch('payment_matching.build',side_effect=Cancelled('isolated cancellation')):dialog.refresh_payment_index()
            require(not dialog.read_ready and not dialog.preview_btn.isEnabled(),'识别刷新取消后不能沿用过期预览保存')
            dialog.deleteLater();dialog=None
            result={'passed':True,'checks':checks,'live_platform':False,**diagnostic()}
        except Exception:result={'passed':False,'checks':checks,'live_platform':False,'error':traceback.format_exc(),**diagnostic()}
        (out/'report.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8')
        if dialog:dialog.close();dialog.deleteLater()
        app.exit(0 if result['passed'] else 1)
    QTimer.singleShot(300,execute)


def start_alias_smoke(app,win,out):
    import os
    from PySide6.QtWidgets import QApplication,QDialog,QLabel,QMessageBox,QPushButton,QTableWidget
    from lifecycle_batch_ui import BatchImport

    marker=json.loads((out/'synthetic.json').read_text('utf-8'))
    path=win.work_repository.path.resolve()
    if (marker.get('synthetic') is not True or marker.get('live_platform') is not False
            or path!=out/'settings/workbench.sqlite3' or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=path.parent):
        raise ValueError('Only isolated payment-alias acceptance data is allowed')
    win.auto_check.stop()
    win.jst_generator.timer.stop();win.jst_generator.stopped=True
    win.aoxiang_workflows.timer.stop();win.aoxiang_workflows.stopping=True
    win.browser_status.paused=True;win.browser_status.timer.stop();win.browser_status.initial.stop()
    result={**diagnostic(),'passed':False,'frozen_exe':bool(getattr(sys,'frozen',False))}
    expected=marker.get('alias_error') or '所选门店对应已解除'
    expected_rows=1 if marker.get('alias_error') else 0
    started=time.monotonic()
    selected=False
    timer=QTimer(app,interval=25)

    def tick():
        nonlocal selected
        box=QApplication.activeModalWidget()
        try:
            if time.monotonic()-started>25:raise TimeoutError('Alias editor did not complete')
            if isinstance(box,QMessageBox) and box.windowTitle()=='解除所选门店对应':
                box.button(QMessageBox.StandardButton.Yes).click()
            elif isinstance(box,QDialog) and box.windowTitle()=='已确认付款来源门店对应':
                table=box.findChild(QTableWidget)
                if not selected:
                    if table.rowCount()!=1:raise AssertionError('Isolated alias row missing')
                    table.selectRow(0)
                    selected=True
                    remove=next(b for b in box.findChildren(QPushButton) if b.text()=='解除所选门店名称对应')
                    QTimer.singleShot(0,box,remove.click)
                else:
                    text=next((label.text() for label in box.findChildren(QLabel) if expected in label.text()),None)
                    if text is not None:
                        if table.rowCount()!=expected_rows:raise AssertionError('Unexpected UI alias row count')
                        if not box.grab().save(str(out/'解除门店对应.png')):raise AssertionError('Missing UI screenshot')
                        result.update(passed=True,note=text,remaining=table.rowCount())
                        timer.stop();box.accept()
        except BaseException:
            result['error']=traceback.format_exc()
            timer.stop()
            if isinstance(box,QDialog):box.reject()

    def execute():
        dialog=BatchImport(win,win,'payment')
        dialog.show()
        action=next(b for b in dialog.findChildren(QPushButton) if b.text()=='维护已确认门店对应')
        timer.start()
        action.click()
        timer.stop()
        dialog.close()
        (out/'alias-ui.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8')
        win._discard_close=True;win.close()

    timer.timeout.connect(tick)
    QTimer.singleShot(250,win,execute)


def start_scoped_smoke(app,win,out):
    """Exercise the scoped dialog and its retained log on isolated orders."""
    import os
    from hashlib import file_digest
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication,QMessageBox

    marker=json.loads((out/'synthetic.json').read_text('utf-8'))
    assert marker['synthetic'] is True and marker['live_platform'] is False
    assert Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()==out/'settings'
    path=win.work_repository.path.resolve()
    assert path==out/'settings/workbench.sqlite3'
    assert not any((path.parent/name).exists() for name in ('aoxiang/config','jst_catalog_sync/browsers'))
    win.jst_generator.stopped=True;win.jst_generator.timer.stop()
    win.aoxiang_workflows.stopping=True;win.aoxiang_workflows.timer.stop()
    if hasattr(win,'auto_check'):win.auto_check.stop()
    errors=[]
    def watch():
        modal=QApplication.activeModalWidget()
        if isinstance(modal,QMessageBox):
            errors.append(modal.windowTitle()+' '+modal.text()+' '+modal.detailedText());modal.accept()
    timer=QTimer(win);timer.setInterval(25);timer.timeout.connect(watch);timer.start()

    def execute():
        import order_lifecycle as service
        import performance_log
        from lifecycle_batch_ui import BatchImport
        from zipfile import ZipFile

        result={'passed':False,'frozen_exe':bool(getattr(sys,'frozen',False)),
                'live_platform':False,'version':diagnostic(),'pid':os.getpid(),'seconds':{}}
        dialog=None
        try:
            fixture=json.loads((out/'scope.json').read_text('utf-8'))
            assert fixture['synthetic_orders'] and len(fixture['scope'])==91
            source=Path(fixture['source_file'])
            with source.open('rb') as stream:assert file_digest(stream,'sha256').hexdigest()==fixture['source_file_sha256']
            dialog=BatchImport(win,win,'payment',fixture['scope']);dialog.show()
            started=time.monotonic();dialog.add_paths([str(source)])
            result['seconds']['read_and_identify']=time.monotonic()-started
            assert dialog.read_ready and len(dialog.documents)==1 and not dialog.issues,dialog.note.text()
            document=dialog.documents[0];matched=document['payment_match']
            assert matched['automatic'] and matched['proof']=='configured_name'
            assert dialog.targets[0].currentData()['number']==fixture['head']['number']
            assert len(document['scan']['rows'])==fixture['rows']==561
            assert dialog.grab().save(str(out/'付款识别.png'))
            dialog.refresh_payment_index()
            assert dialog.read_ready and dialog.targets[0].currentData()['number']==fixture['head']['number']
            started=time.monotonic();QTest.mouseClick(dialog.preview_btn,Qt.MouseButton.LeftButton)
            result['seconds']['review']=time.monotonic()-started
            assert not errors and dialog.review and not dialog.review.save.isEnabled(),errors
            dialog.review.complete.setChecked(True);dialog.review.extra_ack.setChecked(True)
            assert dialog.grab().save(str(out/'付款核对.png'))
            started=time.monotonic();QTest.mouseClick(dialog.review.save,Qt.MouseButton.LeftButton)
            result['seconds']['save']=time.monotonic()-started
            assert not errors and dialog.receipt and len(dialog.receipt)==1 and dialog.receipt[0]['changed'],errors
            saved=service.snapshot(path,fixture['head'])['documents']['payment']
            assert not saved['payload']['pending'] and len(saved['payload']['raw_rows'])==561
            log=out/'light-performance.zip';performance_log.export(performance_log._current.folder,log)
            with ZipFile(log) as archive:
                records=[json.loads(line) for line in archive.read('性能日志.jsonl').splitlines()]
            indexes=[r for r in records if r['kind']=='operation_end' and 'payment_index' in r]
            assert any(r['payment_index'].get('selected')==91 for r in indexes)
            assert any(r['payment_index'].get('generation_cache_misses')==1 for r in indexes)
            assert any(r['payment_index'].get('generation_cache_hits')==1 for r in indexes)
            with source.open('rb') as stream:assert file_digest(stream,'sha256').hexdigest()==fixture['source_file_sha256']
            result.update(passed=True,selected_orders=len(fixture['scope']),rows=fixture['rows'],
                          source_sha256=fixture['source_file_sha256'],saved_digest=saved['digest'],payment_index=indexes)
        except Exception:
            result['error']=traceback.format_exc();result['dialogs']=errors
        (out/'scope-91-report.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8')
        timer.stop()
        if dialog:dialog.close();dialog.deleteLater()
        win._discard_close=True;win.close();QTimer.singleShot(100,lambda:app.exit(0 if result['passed'] else 1))
    QTimer.singleShot(300,execute)
