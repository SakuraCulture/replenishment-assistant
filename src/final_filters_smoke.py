"""Closed synthetic Qt/sign/export acceptance; never a live platform operation."""
import copy,json,time,traceback
from pathlib import Path
from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from version_info import diagnostic,MODEL_VERSION


def start_smoke(app,win,args):
    out=Path(args[0]);out.mkdir(parents=True,exist_ok=True);checks=[];report={};dialogs=[]
    def require(ok,text):
        if not ok:raise AssertionError(text)
        checks.append(text)
    def wait(predicate):
        until=time.monotonic()+20
        while not predicate() and time.monotonic()<until:QTest.qWait(15)
        require(predicate(),'Background task completed')
    def exercise():
        nonlocal report
        try:
            import result_semantics as sem,preissue,normal_delivery,normal_orders,export_receipts,order_identity
            from preissue_ui import FinalListDialog
            from final_list_filter_ui import FilterDialog
            from final_list_bulk_ui import BulkDialog
            from readable_ui import failure_message
            from store_consumables import CATEGORY, GROUP, REASON
            def row(store,sku,step,qty,cat,week,month,price=2):
                return dict(B=store,E=sku,D='合成商品'+sku,AU='山东仓',G='包',BD=step,V=price,S='启用',H=1,I=week,J=month,K=0,L=0,N=0,
                    U='快销',_category=cat,AN=2,AM=1,BH=10,BN=10,AS=qty,BV=qty*price,_source='资料匹配',_meta={'blocking':[],'notes':[]},_audit={},
                    _preview=False,_candidate_qty=qty,_candidate_amount=qty*price,_must_sell=False)
            win.results={}
            for s in ['QA1','QA2']:
                rows=[row(s,'drink',24,24,'饮料',10,30,price=2.25),row(s,'premium',24,24,'饮料',10,30,price=5.51),
                      row(s,'food',12,12,'食品',1,5),row(s,'missing',1,0,None,0,None)]
                supply=row(s,'tape',1,20,CATEGORY,8,15,price=.5)
                supply.update(D='封箱胶带（门店耗材）')
                supply['_meta']['execution_exclusions']=[REASON]
                rows.append(supply)
                win.results[s]={'rows':rows,'store':s,'store_name':'隔离门店'+s,'config':{'parameters':{'cap_days':21}},'budget':{'enabled':False},'summary':sem.summarize(rows),'sources':{'fixture':'synthetic'}}
            win.states={s:{'state':'已完成','name':r['store_name']} for s,r in win.results.items()};win.preissue_drafts={};win.input_dirty=False
            before=copy.deepcopy(win.results);d=FinalListDialog(win,list(win.results));dialogs.append(d);d.show();QTest.qWait(100)
            QTest.mouseClick(d.select_btn, Qt.MouseButton.LeftButton)
            require(len(d.model.checked)==8 and all(key[1]!='tape' for key in d.model.checked),
                    '全部工作商品批量勾选只包含可作业商品')
            d.grab().save(str(out/'01-普通商品批量勾选.png'))
            QTest.mouseClick(d.quick_items[GROUP], Qt.MouseButton.LeftButton)
            require([d.proxy.index(i,3).data() for i in range(d.proxy.rowCount())]==['tape','tape'],
                    '门店耗材分组按门店单独展示，保留供货仓和商品信息')
            d.selection_scope.setCurrentIndex(1)
            require(not d.select_btn.isEnabled() and not d.bulk_btn.isEnabled() and not d.use_listing.isEnabled()
                    and not d.chosen(), '耗材分组只读，包含筛选外的批量范围也不可操作')
            d.grab().save(str(out/'02-门店耗材独立分组.png'))
            d.selection_scope.setCurrentIndex(0)
            QTest.mouseClick(d.quick_items['all'], Qt.MouseButton.LeftButton)
            d.scope.setCurrentText('全部记录（含排除）')
            require(all(d.proxy.index(i,3).data()!='tape' for i in range(d.proxy.rowCount())),
                    '全部记录（含排除）依然排除门店耗材')
            d.scope.setCurrentIndex(0)
            modal_errors=[]
            def configure_filters():
                f=app.activeModalWidget()
                if not isinstance(f,FilterDialog):QTimer.singleShot(20,configure_filters);return
                try:
                    w=f.lists['categories']
                    for i in range(w.count()):w.item(i).setCheckState(Qt.CheckState.Checked if w.item(i).text()=='饮料' else Qt.CheckState.Unchecked)
                    op,low,high=f.numbers['month'];op.setCurrentIndex(op.findData('ge'));low.setText('30')
                    op,low,high=f.numbers['available'];op.setCurrentIndex(op.findData('le'));low.setText('0')
                    op,low,high=f.numbers['price'];op.setCurrentIndex(op.findData('between'));low.setText('2.25');high.setText('5.50')
                    f.grab().save(str(out/'01-filter-editor.png'));f.accept()
                except Exception:modal_errors.append(traceback.format_exc());f.reject()
            QTimer.singleShot(20,configure_filters);d.business_btn.click()
            matched=[d.proxy.index(i,3).data() for i in range(d.proxy.rowCount())]
            require(not modal_errors and matched==['drink','drink'],'Actual decimal unit-price, category, monthly-sales and stock conditions select the two matching rows')
            require(len(d.model.checked)==8 and len(d.chosen())==2 and '筛选外 6 条' in d.metrics.text(),'Hidden checked products preserved and default batch scope excludes them')
            d.grab().save(str(out/'02-filtered-final-list.png'))
            def configure_bulk(cancel=False):
                b=app.activeModalWidget()
                if not isinstance(b,BulkDialog):QTimer.singleShot(20,lambda:configure_bulk(cancel));return
                try:
                    b.reason.setText('隔离验收：按动销补货');b.amount.setText('1');b.preview()
                    require(b.prepared is not None and b.table.model().rowCount()==2,'Batch dialog previews every selected row and its amount change')
                    b.grab().save(str(out/('03-batch-cancel.png' if cancel else '04-batch-preview.png')))
                    if cancel:b.reject()
                    else:b.fill.click()
                except Exception:modal_errors.append(traceback.format_exc());b.reject()
            QTimer.singleShot(20,lambda:configure_bulk(True));d.bulk();require(not d.model.edits['QA1'] and win.results==before,'Cancelling batch preview leaves edits and original results unchanged')
            QTimer.singleShot(20,configure_bulk);d.bulk();require(not modal_errors,'Actual batch modal completes without errors')
            require(all(d.model.edits[s]['drink']['quantity']==48 and len(d.model.edits[s])==1 for s in win.results),'Batch adds each product own minimum pack, writes reason, and protects hidden products')
            d.preview();wait(lambda:d.task is None);require(d.prepared is not None,'Final budget/risk review succeeds after batch reason assignment')
            d.confirm_all.setChecked(True);require(d.apply_btn.isEnabled(),'Apply enabled only after successful review and risk acknowledgement')
            d.apply_btn.click();wait(lambda:d.task is None);require(d.outcome['action']=='apply','Actual apply produces final results')
            win.results=d.outcome['results'];d.deleteLater();dialogs.clear()
            payload={'schema':1,'day':win.job_day,'model_version':MODEL_VERSION,'input_dirty':False,'new_focus':None,'states':win.states,'results':win.results}
            blocked=copy.deepcopy(payload);blocked['preissue_drafts']={'QA1':{'status':'待核对'}}
            repository=normal_orders.Repository(win.work_repository);old_receipts=export_receipts.recent(win.work_repository.path)
            try:normal_delivery.prepare_batch(repository,normal_delivery.probe_payload(blocked,['QA1']),['QA1']);raise AssertionError('Pending draft passed')
            except ValueError as error:require('待核对' in str(error),'Real projected export preflight blocks pending adjustment before signing')
            require(repository.headers()==[] and export_receipts.recent(win.work_repository.path)==old_receipts,'Blocked export creates neither signed order nor misleading export receipt')
            require('关闭占用文件' not in failure_message('门店尚有待核对的签发前调整：QA1'),'Pending-adjustment message does not advise closing Excel')
            from PySide6.QtWidgets import QMessageBox
            win.preissue_drafts={'QA1':{'status':'待核对','edits':{}}};messages=[]
            controller=QTimer(win);controller.setInterval(30)
            def close_message():
                modal=app.activeModalWidget()
                if isinstance(modal,QMessageBox):
                    messages.append(modal.text()+'\n'+modal.informativeText());modal.grab().save(str(out/'05-pending-export-blocked.png'));modal.reject()
            controller.timeout.connect(close_message);controller.start()
            try:win.export_current(['QA1'])
            finally:controller.stop();win.preissue_drafts={}
            (out/'main-entry-messages.json').write_text(json.dumps(messages,ensure_ascii=False,indent=2),'utf-8')
            require(bool(messages) and '应用最终数量' in messages[-1] and '关闭占用文件' not in messages[-1],'Actual main-window sign/export entry stops at preflight with actionable pending-adjustment message')
            require(repository.headers()==[] and export_receipts.recent(win.work_repository.path)==old_receipts,'Actual blocked GUI export creates no signed revision, file or export receipt')
            exports=out/'exports';exports.mkdir();batch=normal_delivery.prepare_batch(repository,payload,['QA1','QA2']);done=normal_delivery.execute_batch(repository,batch,exports)
            require(len(done['paths'])==2 and all(Path(p).is_file() for p in done['paths']),'Reviewed batch signs and exports both isolated stores')
            import openpyxl
            from lifecycle_batch import export_signed
            from normal_exports import HEADERS, SHEETS
            originals=out/'original-signed';originals.mkdir()
            selected=[head for order in done['orders'] for head in order['warehouse_heads']]
            reexports=export_signed(win.work_repository.path,selected,originals)
            require(len(reexports)==2,'Export of the two original signed revisions succeeds')
            for path in [*done['paths'], *reexports]:
                book=openpyxl.load_workbook(path,read_only=True)
                try:
                    require(bool(order_identity.read(book)),'Export retains hidden signed identity')
                    require(book.active.title==SHEETS[-1] and next(book.active.iter_rows(min_row=2, values_only=True),None),
                            'Signed workbook opens on a sheet with product details')
                    codes={row[HEADERS.index('商品编码')] for sheet in SHEETS for row in
                           book[sheet].iter_rows(min_row=2, values_only=True)}
                    require('drink' in codes and 'tape' not in codes,'实际签发与补导文件包含普通商品，排除门店耗材')
                finally:book.close()
            report={'passed':True,**diagnostic(),'checks':checks,'synthetic':True,'live_platform':False}
        except Exception:report={'passed':False,'checks':checks,'error':traceback.format_exc()}
        finally:
            for d in dialogs:d.dirty=False;d.reject();d.deleteLater()
            (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.results={};win.preissue_drafts={};win.job_dirty=False;win._discard_close=True;win.close();QTimer.singleShot(150,lambda:app.exit(0 if report.get('passed') else 1))
    QTimer.singleShot(150,exercise)
